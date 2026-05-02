"""Feature extraction for delay prediction, shared by training and live serving.

The same function runs offline (inside a replay, to build the training set)
and online (inside the processor). Using one code path for both is the
simplest way to avoid training/serving skew.

Every feature is computed from pipeline state at feed time `now`, which only
contains information published up to `now`. That makes leakage structurally
impossible rather than something a reviewer has to check.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from headway.core import Pipeline
from headway.models import TripKey

BERLIN = ZoneInfo("Europe/Berlin")
MIN_HORIZON_S = 300
MAX_HORIZON_S = 1800

NUMERIC_FEATURES = [
    "direction",
    "current_delay",
    "vbb_delay",
    "stops_ahead",
    "horizon_s",
    "hour",
    "dow",
    "delay_trend",
    "leader_headway_s",
    "leader_sched_headway_s",
    "leader_headway_ratio",
    "leader_delay",
]
CATEGORICAL_FEATURES = ["route_id"]
FEATURES = CATEGORICAL_FEATURES + NUMERIC_FEATURES


@dataclass(frozen=True, slots=True)
class Sample:
    trip_id: str
    start_date: str
    stop_sequence: int
    stop_id: str
    made_feed_ts: int
    features: dict[str, float | str | None]

    @property
    def target_key(self) -> tuple[str, str, int]:
        return (self.trip_id, self.start_date, self.stop_sequence)


def _leader(p: Pipeline, route_id: str, direction: int | None, stop_id: str, trip_id: str):  # type: ignore[no-untyped-def]
    lst = p.detector.recent.get((route_id, direction, stop_id), [])
    for i, (actual, tid, sched) in enumerate(lst):
        if tid == trip_id:
            for prev in reversed(lst[:i]):
                if prev[1] != trip_id:
                    return (
                        actual - prev[0],
                        (sched - prev[2]) if sched and prev[2] else None,
                        prev[1],
                    )
            return None
    return None


def samples_for_trip(p: Pipeline, key: TripKey, now: int) -> list[Sample]:
    st = p.engine.trips.get(key)
    if st is None or not st.history:
        return []  # not started yet: nothing observed to propagate
    last_seq, last_stop, _last_actual, last_delay = st.history[-1]
    if last_delay is None:
        return []
    trend = (
        last_delay - st.history[-3][3]
        if len(st.history) >= 3 and st.history[-3][3] is not None
        else 0
    )
    lead = _leader(p, st.route_id, st.direction_id, last_stop, key[0])
    lead_h = lead[0] if lead else None
    lead_sched = lead[1] if lead else None
    lead_delay = None
    if lead:
        lst = p.engine.trips.get((lead[2], key[1]))
        lead_delay = lst.current_delay if lst else None
    local = datetime.fromtimestamp(now, BERLIN)
    out = []
    for seq, obs in sorted(st.pending.items()):
        pt = obs.predicted_time
        if pt is None:
            continue
        horizon = pt - now
        if not (MIN_HORIZON_S <= horizon <= MAX_HORIZON_S):
            continue
        out.append(
            Sample(
                trip_id=key[0],
                start_date=key[1],
                stop_sequence=seq,
                stop_id=obs.stop_id,
                made_feed_ts=now,
                features={
                    "route_id": st.route_id,
                    "direction": st.direction_id if st.direction_id is not None else -1,
                    "current_delay": last_delay,
                    "vbb_delay": obs.delay,
                    "stops_ahead": seq - last_seq,
                    "horizon_s": horizon,
                    "hour": local.hour + local.minute / 60,
                    "dow": local.weekday(),
                    "delay_trend": trend,
                    "leader_headway_s": lead_h,
                    "leader_sched_headway_s": lead_sched,
                    "leader_headway_ratio": (lead_h / lead_sched)
                    if lead_h and lead_sched
                    else None,
                    "leader_delay": lead_delay,
                },
            )
        )
    return out
