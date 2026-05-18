"""The Marey chart document, shared by the live API and the demo exporter.

Both must return the same JSON, because the same page draws both.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

LINES_SQL = """SELECT r.route_id, r.short_name, r.route_type, r.color,
                      array_agg(p.direction_id ORDER BY p.direction_id) AS directions
               FROM routes r JOIN route_patterns p USING (route_id)
               GROUP BY r.route_id ORDER BY r.short_name"""


def build_marey(
    route_id: str,
    direction: int,
    window: tuple[int, int],
    stop_ids: Sequence[str],
    names: Mapping[str, str],
    arrivals: Iterable[Mapping[str, Any]],
    live: Iterable[Mapping[str, Any]],
    incidents: list[dict[str, Any]],
) -> dict[str, Any]:
    """arrivals: rows ordered by trip and time. live: trip_id plus its upcoming stops."""
    idx = {s: i for i, s in enumerate(stop_ids)}
    trips: dict[str, dict[str, Any]] = {}

    def entry(trip_id: str) -> dict[str, Any]:
        return trips.setdefault(trip_id, {"trip_id": trip_id, "actual": [], "predicted": []})

    for a in arrivals:
        if a["stop_id"] in idx:
            entry(a["trip_id"])["actual"].append([idx[a["stop_id"]], a["actual_ts"], a["delay_s"]])
    for row in live:
        ups = row["upcoming"]
        if not isinstance(ups, list):
            ups = json.loads(ups)
        pts = [
            [idx[u["stop_id"]], u["t"], u["delay"]] for u in ups if u["stop_id"] in idx and u["t"]
        ]
        if pts:
            entry(row["trip_id"])["predicted"] = pts
    return {
        "route_id": route_id,
        "direction": direction,
        "window": list(window),
        "stops": [{"stop_id": s, "name": names.get(s, s)} for s in stop_ids],
        "trips": list(trips.values()),
        "incidents": incidents,
    }
