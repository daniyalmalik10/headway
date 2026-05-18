"""Export a recorded period as static files, so the page works without a server.

The events are replayed through the same Pipeline the processor runs, and each
frame is taken at its own moment. Predictions and open incidents are therefore
what Headway knew then, not what it learned later (the database only keeps the
current predictions, so they cannot be read back from there).

Layout: meta.json, lines.json, scorecard.json and marey/<route_id>-<direction>.json,
which holds {"frames": [...]}, each frame being one /api/lines/{id}/marey response.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row

from headway.core import Pipeline
from headway.marey import LINES_SQL, build_marey
from headway.models import Arrival, Event, IncidentEvent, Output

BERLIN = ZoneInfo("Europe/Berlin")
STEP_S = 300
WINDOW_S = 3600
# The page draws 15 minutes ahead. VBB lists the whole day's S-Bahn trips, so without
# this cut every frame would carry hundreds of trips that are never drawn.
LOOKAHEAD_S = 900

RouteKey = tuple[str, int]


def berlin_ts(day: date, hhmm: str) -> int:
    return int(datetime.combine(day, time.fromisoformat(hhmm), BERLIN).timestamp())


def load_static(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    """Lines, stop order and stop names, as the API reads them."""
    with conn.cursor(row_factory=dict_row) as cur:
        lines = cur.execute(LINES_SQL).fetchall()
        patterns = cur.execute("SELECT * FROM route_patterns").fetchall()
        stops = cur.execute("SELECT stop_id, name FROM stops").fetchall()
    return {
        "lines": lines,
        "patterns": {(p["route_id"], p["direction_id"]): p["stop_ids"] for p in patterns},
        "names": {s["stop_id"]: s["name"] for s in stops},
    }


class Recorder:
    """Keeps in memory what the processor writes to `arrivals` and `incidents`."""

    def __init__(self, grace_s: int):
        self.pipeline = Pipeline.create(grace_s)
        self.arrivals: dict[RouteKey, dict[tuple[str, str, int], Arrival]] = defaultdict(dict)
        self.incidents: dict[str, dict[str, Any]] = {}

    def process(self, event: Event) -> None:
        for o in self.pipeline.process(event):
            self._record(o)

    def _record(self, o: Output) -> None:
        if isinstance(o, Arrival):
            if o.direction_id is not None:
                rows = self.arrivals[o.route_id, o.direction_id]
                rows.setdefault((o.trip_id, o.start_date, o.stop_sequence), o)
        elif o.action == "opened":
            self.incidents.setdefault(o.incident_id, _incident_row(o))
        elif row := self.incidents.get(o.incident_id):
            row["last_ts"] = o.feed_ts
            if o.action == "closed":
                row["closed_ts"] = o.feed_ts
                return
            row["observations"] = o.observations
            row["stops"] = list(o.stops)
            ratios = [r for r in (row["worst_ratio"], o.ratio) if r is not None]
            if ratios:
                row["worst_ratio"] = min(ratios) if row["kind"] == "bunching" else max(ratios)

    def frame(self, key: RouteKey, at: int, static: dict[str, Any]) -> dict[str, Any]:
        route_id, direction = key
        start = at - WINDOW_S
        arrivals = [
            {
                "trip_id": a.trip_id,
                "stop_id": a.stop_id,
                "actual_ts": a.actual_ts,
                "delay_s": a.delay_s,
            }
            for a in self.arrivals[key].values()
            if start <= a.actual_ts <= at
        ]
        arrivals.sort(key=lambda a: (a["trip_id"], a["actual_ts"]))
        live = []
        for (trip_id, _), st in sorted(self.pipeline.engine.trips.items()):
            if (st.route_id, st.direction_id) == key:
                upcoming = [
                    {"stop_id": o.stop_id, "t": o.predicted_time, "delay": o.delay}
                    for _, o in sorted(st.pending.items())
                    if o.predicted_time is not None and o.predicted_time <= at + LOOKAHEAD_S
                ]
                live.append({"trip_id": trip_id, "upcoming": upcoming})
        incidents = [
            dict(i)
            for i in self.incidents.values()
            if (i["route_id"], i["direction_id"]) == key
            and i["last_ts"] >= start
            and i["opened_ts"] <= at
        ]
        incidents.sort(key=lambda i: i["opened_ts"])
        stop_ids = static["patterns"][key]
        return build_marey(
            route_id, direction, (start, at), stop_ids, static["names"], arrivals, live, incidents
        )


def _incident_row(o: IncidentEvent) -> dict[str, Any]:
    return {
        "incident_id": o.incident_id,
        "kind": o.kind,
        "route_id": o.route_id,
        "direction_id": o.direction_id,
        "leader_trip": o.leader_trip,
        "follower_trip": o.follower_trip,
        "opened_ts": o.feed_ts,
        "last_ts": o.feed_ts,
        "closed_ts": None,
        "worst_ratio": o.ratio,
        "observations": o.observations,
        "stops": list(o.stops),
    }


def export_demo(
    events: Iterable[Event],
    static: dict[str, Any],
    day: date,
    start_ts: int,
    end_ts: int,
    out: Path,
    scorecard: dict[str, Any] | None = None,
    grace_s: int = 90,
) -> dict[str, Any]:
    """Write the demo files and return meta.json's content. Events must be in log order."""
    if end_ts <= start_ts:
        raise ValueError("the end must be after the start")
    sim = [ln["route_id"].startswith("sim-") for ln in static["lines"]]
    if not sim or any(sim) != all(sim):
        raise ValueError("expected either VBB or simulator routes; run `headway load-static` first")
    bad = [r for r, _ in static["patterns"] if not re.fullmatch(r"[\w.-]+", r)]
    if bad:
        raise ValueError(f"route ids not usable as file names: {bad[:3]}")

    rec = Recorder(grace_s)
    times = list(range(start_ts, end_ts + 1, STEP_S))
    frames: dict[RouteKey, list[dict[str, Any]]] = {k: [] for k in static["patterns"]}
    last_ts = None
    taken = 0

    def take(at: int) -> None:
        for key, fs in frames.items():
            fs.append(rec.frame(key, at, static))

    for e in events:
        while taken < len(times) and e.feed_ts > times[taken]:
            take(times[taken])
            taken += 1
        if taken == len(times):
            break
        rec.process(e)
        last_ts = e.feed_ts
    # The recording may end a little before the last frame, but not much.
    if last_ts is None or last_ts < end_ts - STEP_S:
        raise ValueError("the archive does not cover the whole period")
    for at in times[taken:]:
        take(at)

    seen: Counter[str] = Counter()
    for (route_id, _), fs in frames.items():
        seen[route_id] += sum(len(t["actual"]) for f in fs for t in f["trips"])
    if not seen.total():
        raise ValueError("no arrivals in this period, so there is nothing to show")

    meta = {
        "source": "simulator" if sim[0] else "vbb",
        "date": day.isoformat(),
        "start_ts": start_ts,
        "end_ts": times[-1],
        "step_s": STEP_S,
        "default_route": seen.most_common(1)[0][0],
    }
    marey = out / "marey"
    marey.mkdir(parents=True, exist_ok=True)
    for old in marey.glob("*.json"):
        old.unlink()
    for (route_id, direction), fs in frames.items():
        _write(marey / f"{route_id}-{direction}.json", {"frames": fs})
    _write(out / "lines.json", static["lines"])
    _write(out / "scorecard.json", scorecard)
    _write(out / "meta.json", meta)
    return meta


def _write(path: Path, doc: Any) -> None:
    path.write_text(json.dumps(doc, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
