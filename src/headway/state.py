"""State engine: infer what actually happened from a stream of predictions.

GTFS-Realtime only ever says where VBB *predicts* a train will be. This module
turns that into "trip T arrived at stop S at time X" using three rules, applied
in feed time (the header timestamp), never wall-clock time:

1. dropped  - a stop vanished from the front of the trip's update list, so the
              train has passed it. Actual = the last prediction we saw for it.
2. time     - feed time passed the last prediction plus a grace period and VBB
              kept the stop in the list. Actual = that last prediction.
3. removed  - the whole trip left the feed; stops whose prediction has passed
              are finalized, the rest are discarded as unknown.

Each (trip, service date, stop sequence) is finalized at most once, which is
what makes downstream writes idempotent. The engine is a pure function of the
events it has seen and can be checkpointed to a dict and restored exactly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from headway.models import Arrival, ArrivalMethod, Event, StopObs, TripKey, TripSnapshot

FINALIZE_GRACE_S = 90  # feed time past a prediction before we accept it as actual
TRIP_GC_S = 2 * 3600  # forget trips not seen for this long (e.g. missed removals)
HISTORY_LEN = 6


@dataclass
class TripState:
    route_id: str
    direction_id: int | None
    last_feed_ts: int
    pending: dict[int, StopObs] = field(default_factory=dict)  # seq -> latest obs
    finalized: set[int] = field(default_factory=set)
    # (stop_sequence, stop_id, actual_ts, delay_s) of recent arrivals, oldest first
    history: list[tuple[int, str, int, int | None]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "direction_id": self.direction_id,
            "last_feed_ts": self.last_feed_ts,
            "pending": [[seq, _obs_to_list(o)] for seq, o in self.pending.items()],
            "finalized": sorted(self.finalized),
            "history": [list(h) for h in self.history],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TripState:
        return cls(
            route_id=d["route_id"],
            direction_id=d["direction_id"],
            last_feed_ts=d["last_feed_ts"],
            pending={int(seq): _obs_from_list(o) for seq, o in d["pending"]},
            finalized=set(d["finalized"]),
            history=[(h[0], h[1], h[2], h[3]) for h in d["history"]],
        )

    @property
    def current_delay(self) -> int | None:
        return self.history[-1][3] if self.history else None


def _obs_to_list(o: StopObs) -> list[Any]:
    return [
        o.stop_sequence,
        o.stop_id,
        o.arrival_time,
        o.arrival_delay,
        o.departure_time,
        o.departure_delay,
        o.skipped,
    ]


def _obs_from_list(v: list[Any]) -> StopObs:
    return StopObs(*v)


@dataclass
class StateEngine:
    grace_s: int = FINALIZE_GRACE_S
    watermark: int = 0
    trips: dict[TripKey, TripState] = field(default_factory=dict)
    late_events: int = 0
    stale_trip_updates: int = 0

    # ------------------------------------------------------------------ API
    def apply(self, event: Event) -> list[Arrival]:
        if event.feed_ts < self.watermark:
            # The log has a single writer, so this only happens when inputs are
            # merged or replayed out of order. Late data is dropped and counted.
            self.late_events += 1
            return []
        out: list[Arrival] = []
        if event.type == "trip_upserted" and event.trip is not None:
            out += self._on_upsert(event.feed_ts, event.trip)
        elif event.type == "trip_removed" and event.trip_key is not None:
            out += self._on_removed(event.feed_ts, event.trip_key)
        if event.feed_ts > self.watermark:
            self.watermark = event.feed_ts
            out += self._on_clock(event.feed_ts)
        out.sort(key=lambda a: (a.actual_ts, a.trip_id, a.start_date, a.stop_sequence))
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "grace_s": self.grace_s,
            "watermark": self.watermark,
            "late_events": self.late_events,
            "stale_trip_updates": self.stale_trip_updates,
            "trips": [[list(k), t.to_dict()] for k, t in self.trips.items()],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StateEngine:
        eng = cls(grace_s=d["grace_s"], watermark=d["watermark"])
        eng.late_events = d.get("late_events", 0)
        eng.stale_trip_updates = d.get("stale_trip_updates", 0)
        eng.trips = {(k[0], k[1]): TripState.from_dict(t) for k, t in d["trips"]}
        return eng

    # ------------------------------------------------------------- handlers
    def _on_upsert(self, ts: int, snap: TripSnapshot) -> list[Arrival]:
        st = self.trips.get(snap.key)
        if st is not None and ts < st.last_feed_ts:
            self.stale_trip_updates += 1
            return []
        if snap.canceled:
            self.trips.pop(snap.key, None)
            return []
        if st is None:
            st = TripState(snap.route_id, snap.direction_id, ts)
            self.trips[snap.key] = st
        st.last_feed_ts = ts
        out: list[Arrival] = []

        live = [s for s in snap.stops if not s.skipped and s.predicted_time is not None]
        if live:
            first_seq = live[0].stop_sequence
            for seq in sorted(st.pending):
                if seq < first_seq:
                    out.append(self._finalize(snap.key, st, seq, "dropped", ts))
        for s in snap.stops:
            if s.stop_sequence in st.finalized:
                continue
            if s.skipped:
                st.pending.pop(s.stop_sequence, None)
                st.finalized.add(s.stop_sequence)
            elif s.predicted_time is not None:
                st.pending[s.stop_sequence] = s
        return out

    def _on_removed(self, ts: int, key: TripKey) -> list[Arrival]:
        st = self.trips.pop(key, None)
        if st is None:
            return []
        out = []
        for seq in sorted(st.pending):
            pt = st.pending[seq].predicted_time
            if pt is not None and pt <= ts + self.grace_s:
                out.append(self._finalize(key, st, seq, "removed", ts))
        return out

    def _on_clock(self, ts: int) -> list[Arrival]:
        out: list[Arrival] = []
        for key in sorted(self.trips):
            st = self.trips[key]
            if ts - st.last_feed_ts > TRIP_GC_S:
                del self.trips[key]
                continue
            due = [
                seq
                for seq, o in st.pending.items()
                if o.predicted_time is not None and o.predicted_time + self.grace_s <= ts
            ]
            if due:
                # A train cannot skip a stop: finalize everything up to the
                # furthest stop that is due, in order.
                horizon = max(due)
                for seq in sorted(s for s in st.pending if s <= horizon):
                    out.append(self._finalize(key, st, seq, "time", ts))
        return out

    def _finalize(
        self, key: TripKey, st: TripState, seq: int, method: ArrivalMethod, ts: int
    ) -> Arrival:
        obs = st.pending.pop(seq)
        st.finalized.add(seq)
        actual = obs.predicted_time
        assert actual is not None
        st.history.append((seq, obs.stop_id, actual, obs.delay))
        del st.history[:-HISTORY_LEN]
        return Arrival(
            trip_id=key[0],
            start_date=key[1],
            route_id=st.route_id,
            direction_id=st.direction_id,
            stop_id=obs.stop_id,
            stop_sequence=seq,
            scheduled_ts=obs.scheduled_time,
            actual_ts=actual,
            delay_s=obs.delay,
            method=method,
            finalized_feed_ts=ts,
        )
