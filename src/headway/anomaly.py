"""Bunching and gap detection from inferred arrivals.

For every arrival we look up the train that arrived just before it at the same
stop on the same line and direction, and compare the actual headway with the
scheduled headway between those two trips:

    ratio = actual headway / scheduled headway

- bunching: ratio < 0.25 (two trains nearly together)
- gap:      ratio > 2.0 and at least 5 minutes longer than planned

A single bad stop is noise, so an incident opens only after `open_after`
consecutive bad observations for the same pair of trains, and closes only when
the ratio recovers past a looser threshold (hysteresis) or the pair goes quiet.
Only frequent service (scheduled headway 1 to 20 minutes) is checked.
"""

from __future__ import annotations

import bisect
from dataclasses import asdict, dataclass, field
from typing import Any

from headway.models import Arrival, IncidentEvent, IncidentKind

PairKey = tuple[str, int | None, str, str]  # route, direction, leader trip, follower trip
StopKey = tuple[str, int | None, str]  # route, direction, stop_id


@dataclass(frozen=True)
class Thresholds:
    bunch_ratio: float = 0.25
    bunch_clear: float = 0.5
    gap_ratio: float = 2.0
    gap_min_excess_s: int = 300
    gap_clear: float = 1.5
    min_sched_s: int = 60
    max_sched_s: int = 1200
    open_after: int = 2
    stale_after_s: int = 900


@dataclass
class PairState:
    last_ts: int
    bunch_count: int = 0
    gap_count: int = 0
    open_kind: IncidentKind | None = None
    open_id: str | None = None
    observations: int = 0
    worst_ratio: float | None = None
    stops: list[str] = field(default_factory=list)


@dataclass
class HeadwayDetector:
    th: Thresholds = field(default_factory=Thresholds)
    # per stop: sorted list of (actual_ts, trip_id, scheduled_ts)
    recent: dict[StopKey, list[tuple[int, str, int | None]]] = field(default_factory=dict)
    pairs: dict[PairKey, PairState] = field(default_factory=dict)
    # latest observed headway per stop, for the predictor and the live view
    last_headway: dict[StopKey, tuple[int, int | None, str]] = field(default_factory=dict)

    def on_arrival(self, a: Arrival) -> list[IncidentEvent]:
        sk: StopKey = (a.route_id, a.direction_id, a.stop_id)
        lst = self.recent.setdefault(sk, [])
        item = (a.actual_ts, a.trip_id, a.scheduled_ts)
        idx = bisect.bisect_left(lst, item)
        lst.insert(idx, item)
        del lst[: max(0, len(lst) - 4)]
        idx = lst.index(item)
        prev = next((p for p in reversed(lst[:idx]) if p[1] != a.trip_id), None)
        if prev is None or prev[2] is None or a.scheduled_ts is None:
            return []
        sched_h = a.scheduled_ts - prev[2]
        if not (self.th.min_sched_s <= sched_h <= self.th.max_sched_s):
            return []
        act_h = a.actual_ts - prev[0]
        ratio = round(act_h / sched_h, 4)
        self.last_headway[sk] = (act_h, sched_h, prev[1])
        return self._observe(
            (a.route_id, a.direction_id, prev[1], a.trip_id), a, ratio, act_h - sched_h
        )

    def on_clock(self, ts: int) -> list[IncidentEvent]:
        out: list[IncidentEvent] = []
        for pk in sorted(self.pairs, key=_pair_sort):
            ps = self.pairs[pk]
            if ts - ps.last_ts <= self.th.stale_after_s:
                continue
            if ps.open_kind is not None:
                out.append(self._event(pk, ps, "closed", ts, None, None))
            del self.pairs[pk]
        for sk in [k for k, v in self.recent.items() if v and ts - v[-1][0] > 4 * 3600]:
            del self.recent[sk]
            self.last_headway.pop(sk, None)
        return out

    # ----------------------------------------------------------------- internals
    def _observe(self, pk: PairKey, a: Arrival, ratio: float, excess: int) -> list[IncidentEvent]:
        th = self.th
        ps = self.pairs.get(pk)
        if ps is None:
            ps = self.pairs[pk] = PairState(last_ts=a.finalized_feed_ts)
        ps.last_ts = max(ps.last_ts, a.finalized_feed_ts)
        is_bunch = ratio < th.bunch_ratio
        is_gap = ratio > th.gap_ratio and excess >= th.gap_min_excess_s
        out: list[IncidentEvent] = []
        ts = a.finalized_feed_ts

        if is_bunch or is_gap:
            kind: IncidentKind = "bunching" if is_bunch else "gap"
            if kind == "bunching":
                ps.bunch_count, ps.gap_count = ps.bunch_count + 1, 0
            else:
                ps.gap_count, ps.bunch_count = ps.gap_count + 1, 0
            count = ps.bunch_count if kind == "bunching" else ps.gap_count
            if ps.open_kind == kind:
                self._track(ps, a.stop_id, ratio, kind)
                out.append(self._event(pk, ps, "updated", ts, a.stop_id, ratio))
            elif count >= th.open_after:
                if ps.open_kind is not None:
                    out.append(self._event(pk, ps, "closed", ts, a.stop_id, ratio))
                ps.open_kind = kind
                ps.open_id = f"{kind}:{pk[0]}:{pk[1]}:{pk[2]}:{pk[3]}:{ts}"
                ps.observations, ps.worst_ratio, ps.stops = 0, None, []
                self._track(ps, a.stop_id, ratio, kind)
                out.append(self._event(pk, ps, "opened", ts, a.stop_id, ratio))
        else:
            ps.bunch_count = ps.gap_count = 0
            cleared = (ps.open_kind == "bunching" and ratio >= th.bunch_clear) or (
                ps.open_kind == "gap" and ratio <= th.gap_clear
            )
            if cleared:
                out.append(self._event(pk, ps, "closed", ts, a.stop_id, ratio))
                ps.open_kind = ps.open_id = None
        return out

    @staticmethod
    def _track(ps: PairState, stop_id: str, ratio: float, kind: IncidentKind) -> None:
        ps.observations += 1
        ps.stops.append(stop_id)
        if ps.worst_ratio is None:
            ps.worst_ratio = ratio
        else:
            ps.worst_ratio = (
                min(ps.worst_ratio, ratio) if kind == "bunching" else max(ps.worst_ratio, ratio)
            )

    @staticmethod
    def _event(pk: PairKey, ps: PairState, action, ts, stop_id, ratio) -> IncidentEvent:  # type: ignore[no-untyped-def]
        assert ps.open_kind is not None and ps.open_id is not None
        return IncidentEvent(
            incident_id=ps.open_id,
            action=action,
            kind=ps.open_kind,
            route_id=pk[0],
            direction_id=pk[1],
            leader_trip=pk[2],
            follower_trip=pk[3],
            feed_ts=ts,
            stop_id=stop_id,
            ratio=ratio,
            observations=ps.observations,
            stops=tuple(ps.stops),
        )

    # -------------------------------------------------------------- checkpoint
    def to_dict(self) -> dict[str, Any]:
        return {
            "th": asdict(self.th),
            "recent": [[list(k), [list(x) for x in v]] for k, v in self.recent.items()],
            "pairs": [[list(k), asdict(v)] for k, v in self.pairs.items()],
            "last_headway": [[list(k), list(v)] for k, v in self.last_headway.items()],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> HeadwayDetector:
        det = cls(th=Thresholds(**d["th"]))
        det.recent = {(k[0], k[1], k[2]): [(x[0], x[1], x[2]) for x in v] for k, v in d["recent"]}
        det.pairs = {(k[0], k[1], k[2], k[3]): PairState(**v) for k, v in d["pairs"]}
        det.last_headway = {(k[0], k[1], k[2]): (v[0], v[1], v[2]) for k, v in d["last_headway"]}
        return det


def _pair_sort(pk: PairKey) -> tuple[str, int, str, str]:
    return (pk[0], -1 if pk[1] is None else pk[1], pk[2], pk[3])
