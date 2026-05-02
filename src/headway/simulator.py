"""Synthetic rail lines that produce GTFS-Realtime-shaped data.

Used for tests, for the demo when VBB is down, and to exercise the ML pipeline
before weeks of real archive exist. Output is always labelled synthetic.

The physics are deliberately simple but produce real bunching:
- A train's dwell time grows with the time since the previous train left the
  stop (more waiting passengers), so a late train gets later and the one behind
  it catches up. This is the classic bus/train bunching feedback loop.
- Random incidents (door faults) add exponential delays.
- A train cannot enter a platform until the previous one left plus a minimum
  separation.

Published predictions mimic a typical agency: the current delay is carried
forward to every later stop ("persistence"), and the next stop is exact once
the train is under 60 s away. That is the baseline a model should beat.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from headway.models import StopObs, TripSnapshot

BERLIN = ZoneInfo("Europe/Berlin")


@dataclass(frozen=True)
class LineSpec:
    route_id: str
    short_name: str
    n_stops: int
    run_s: int  # scheduled run time between stops, excluding dwell
    dwell_s: int  # scheduled dwell
    peak_headway_s: int
    offpeak_headway_s: int
    incident_p: float  # chance per stop visit of a door/medical incident
    incident_mean_s: float
    alpha: float  # extra dwell seconds per second since the previous train

    def stop_ids(self) -> list[str]:
        return [f"{self.route_id}:s{i:02d}" for i in range(1, self.n_stops + 1)]


DEFAULT_LINES = (
    LineSpec("sim-u1", "SU1", 14, 100, 25, 300, 600, 0.010, 120.0, 0.10),
    LineSpec("sim-s1", "SS1", 12, 150, 35, 600, 1200, 0.020, 180.0, 0.06),
)

STATION_NAMES = [
    "Alexanderplatz",
    "Jannowitzbrücke",
    "Ostbahnhof",
    "Warschauer Str",
    "Ostkreuz",
    "Frankfurter Allee",
    "Storkower Str",
    "Landsberger Allee",
    "Greifswalder Str",
    "Prenzlauer Allee",
    "Schönhauser Allee",
    "Gesundbrunnen",
    "Wedding",
    "Westhafen",
]


@dataclass
class SimTrip:
    trip_id: str
    start_date: str
    line: LineSpec
    sched_arr: list[int]
    act_arr: list[int]
    act_dep: list[int]


def _ts(d: date, seconds: int) -> int:
    midnight = datetime(d.year, d.month, d.day, tzinfo=BERLIN)
    return int((midnight + timedelta(seconds=seconds)).timestamp())


def _dispatch_times(line: LineSpec, d: date) -> list[int]:
    weekend = d.weekday() >= 5
    out, t = [], 5 * 3600
    while t < 23 * 3600:
        out.append(t)
        hour = t // 3600
        peak = not weekend and (7 <= hour < 10 or 16 <= hour < 19)
        t += line.peak_headway_s if peak else line.offpeak_headway_s
    return out


def simulate_line_day(line: LineSpec, d: date, seed: int) -> list[SimTrip]:
    rng = random.Random(f"{seed}:{line.route_id}:{d.isoformat()}")
    sd = d.strftime("%Y%m%d")
    trips: list[SimTrip] = []
    prev_dep: list[int] | None = None
    prev_base: int | None = None
    for i, disp in enumerate(_dispatch_times(line, d)):
        base = _ts(d, disp)
        sched = [base + k * (line.run_s + line.dwell_s) for k in range(line.n_stops)]
        arr, dep = [0] * line.n_stops, [0] * line.n_stops
        sched_gap = (base - prev_base) if prev_base is not None else line.offpeak_headway_s
        for k in range(line.n_stops):
            if k == 0:
                a = sched[0] + int(rng.expovariate(1 / 20))
            else:
                run = line.run_s * rng.uniform(0.96, 1.06)
                a = int(dep[k - 1] + run)
            if prev_dep is not None:
                a = max(a, prev_dep[k] + 60)  # platform still occupied
            # Dwell equals the plan when trains run on their scheduled headway,
            # and grows or shrinks with the actual gap to the train in front.
            since_prev = (a - prev_dep[k] + line.dwell_s) if prev_dep is not None else sched_gap
            dwell = line.dwell_s + line.alpha * (since_prev - sched_gap) + rng.gauss(0, 4)
            if rng.random() < line.incident_p:
                dwell += rng.expovariate(1 / line.incident_mean_s)
            dwell = min(max(dwell, 15), 900)
            arr[k] = a
            # Trains hold if more than 30 s early.
            dep[k] = max(int(a + dwell), sched[k] + line.dwell_s - 30)
        trips.append(SimTrip(f"{line.route_id}-{i:03d}", sd, line, sched, arr, dep))
        prev_dep, prev_base = dep, base
    return trips


def _jitter(trip_id: str, start_date: str, k: int) -> int:
    return random.Random(f"{trip_id}:{start_date}:{k}").randint(-15, 15)


def _snapshot_for(trip: SimTrip, t: int) -> TripSnapshot | None:
    """What an agency feed would publish for this trip at time t."""
    n = trip.line.n_stops
    if t < trip.sched_arr[0] - 900 or t > trip.act_arr[-1] + 30:
        return None
    upcoming = [k for k in range(n) if trip.act_arr[k] > t]
    if not upcoming:
        return None
    first = upcoming[0]
    if first == 0:
        cur_delay = max(0, t - trip.sched_arr[0]) if t > trip.sched_arr[0] else 0
    else:
        cur_delay = trip.act_dep[first - 1] - (trip.sched_arr[first - 1] + trip.line.dwell_s)
        # While travelling, a train that is overdue at the next stop is at least that late.
        cur_delay = max(cur_delay, t - trip.sched_arr[first])
    stops = []
    for k in upcoming:
        if k == first and trip.act_arr[k] - t <= 60:
            # Near the platform the agency knows well, but not perfectly.
            pred = trip.act_arr[k] + _jitter(trip.trip_id, trip.start_date, k)
        else:
            pred = max(trip.sched_arr[k] + cur_delay, t + 1)
        delay = pred - trip.sched_arr[k]
        stops.append(
            StopObs(
                stop_sequence=k + 1,
                stop_id=trip.line.stop_ids()[k],
                arrival_time=pred,
                arrival_delay=delay,
            )
        )
    return TripSnapshot(
        trip_id=trip.trip_id,
        start_date=trip.start_date,
        route_id=trip.line.route_id,
        direction_id=0,
        stops=tuple(stops),
    )


def simulate(
    start: date,
    days: int,
    interval_s: int = 30,
    seed: int = 7,
    lines: tuple[LineSpec, ...] = DEFAULT_LINES,
) -> Iterator[tuple[int, list[TripSnapshot]]]:
    """Yield (feed_ts, trips) snapshots, day after day, in time order."""
    for di in range(days):
        d = start + timedelta(days=di)
        trips = [t for line in lines for t in simulate_line_day(line, d, seed)]
        t0, t1 = _ts(d, 4 * 3600 + 45 * 60), _ts(d, 24 * 3600 + 30 * 60)
        for t in range(t0, t1, interval_s):
            snaps = [s for tr in trips if (s := _snapshot_for(tr, t)) is not None]
            yield t, snaps


def ground_truth(start: date, days: int, seed: int = 7, lines=DEFAULT_LINES) -> dict:  # type: ignore[no-untyped-def]
    """Actual arrival times, to measure how well the state engine infers them."""
    out = {}
    for di in range(days):
        d = start + timedelta(days=di)
        for line in lines:
            for tr in simulate_line_day(line, d, seed):
                for k in range(line.n_stops):
                    out[(tr.trip_id, tr.start_date, k + 1)] = tr.act_arr[k]
    return out


def static_metadata(lines: tuple[LineSpec, ...] = DEFAULT_LINES) -> dict:  # type: ignore[no-untyped-def]
    routes = [
        {"route_id": ln.route_id, "short_name": ln.short_name, "route_type": 400, "color": None}
        for ln in lines
    ]
    stops, patterns = [], []
    for ln in lines:
        ids = ln.stop_ids()
        for i, sid in enumerate(ids):
            stops.append(
                {
                    "stop_id": sid,
                    "name": f"{STATION_NAMES[i % len(STATION_NAMES)]} ({ln.short_name})",
                    "lat": None,
                    "lon": None,
                }
            )
        patterns.append({"route_id": ln.route_id, "direction_id": 0, "stop_ids": ids})
    return {"routes": routes, "stops": stops, "patterns": patterns, "trips": {}}
