"""Load the rail subset of a static GTFS zip (VBB publishes one weekly).

We keep only what the realtime side needs: rail routes, their trips (to fill
in route_id/direction_id when the realtime feed omits them), stop names, and
one canonical stop order per route and direction for the Marey chart.
stop_times.txt is large, so it is streamed and filtered, never loaded whole.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg


def _rows(zf: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def extract_rail(zip_path: Path, route_types: list[int]) -> dict[str, Any]:
    keep_types = set(route_types)
    with zipfile.ZipFile(zip_path) as zf:
        routes = [
            {
                "route_id": r["route_id"],
                "short_name": r.get("route_short_name")
                or r.get("route_long_name")
                or r["route_id"],
                "route_type": int(r["route_type"]),
                "color": r.get("route_color") or None,
            }
            for r in _rows(zf, "routes.txt")
            if r.get("route_type", "").isdigit() and int(r["route_type"]) in keep_types
        ]
        route_ids = {r["route_id"] for r in routes}
        trips: dict[str, tuple[str, int | None]] = {}
        for t in _rows(zf, "trips.txt"):
            if t["route_id"] in route_ids:
                d = t.get("direction_id", "")
                trips[t["trip_id"]] = (t["route_id"], int(d) if d.isdigit() else None)

        # Longest stop pattern per (route, direction) becomes the canonical order.
        seqs: dict[str, list[tuple[int, str]]] = {}
        for st in _rows(zf, "stop_times.txt"):
            if st["trip_id"] in trips:
                seqs.setdefault(st["trip_id"], []).append((int(st["stop_sequence"]), st["stop_id"]))
        best: dict[tuple[str, int], list[str]] = {}
        for trip_id, lst in seqs.items():
            route_id, direction = trips[trip_id]
            key = (route_id, direction if direction is not None else 0)
            ordered = [s for _, s in sorted(lst)]
            if len(ordered) > len(best.get(key, [])):
                best[key] = ordered
        stop_ids = {s for lst in best.values() for s in lst}
        stops = [
            {
                "stop_id": s["stop_id"],
                "name": s.get("stop_name", s["stop_id"]),
                "lat": float(s["stop_lat"]) if s.get("stop_lat") else None,
                "lon": float(s["stop_lon"]) if s.get("stop_lon") else None,
            }
            for s in _rows(zf, "stops.txt")
            if s["stop_id"] in stop_ids
        ]
    patterns = [
        {"route_id": r, "direction_id": d, "stop_ids": ids} for (r, d), ids in sorted(best.items())
    ]
    return {"routes": routes, "stops": stops, "patterns": patterns, "trips": trips}


def download(url: str, dest: Path, user_agent: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with httpx.stream(
        "GET", url, headers={"User-Agent": user_agent}, follow_redirects=True, timeout=120
    ) as r:
        r.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    tmp.replace(dest)
    return dest


def store(conn: psycopg.Connection[Any], meta: dict[str, Any]) -> None:
    """Replace static tables with the given metadata in one transaction."""
    with conn.transaction(), conn.cursor() as cur:
        for table in ("routes", "stops", "route_patterns", "static_trips"):
            cur.execute(f"DELETE FROM {table}")
        cur.executemany(
            "INSERT INTO routes VALUES (%(route_id)s, %(short_name)s, %(route_type)s, %(color)s)",
            meta["routes"],
        )
        cur.executemany(
            "INSERT INTO stops VALUES (%(stop_id)s, %(name)s, %(lat)s, %(lon)s)", meta["stops"]
        )
        cur.executemany(
            "INSERT INTO route_patterns VALUES (%(route_id)s, %(direction_id)s, %(stop_ids)s)",
            meta["patterns"],
        )
        cur.executemany(
            "INSERT INTO static_trips VALUES (%s, %s, %s)",
            [(t, r, d) for t, (r, d) in meta["trips"].items()],
        )


def load_index(conn: psycopg.Connection[Any]) -> tuple[set[str], dict[str, tuple[str, int | None]]]:
    route_ids = {r[0] for r in conn.execute("SELECT route_id FROM routes").fetchall()}
    trips = {
        r[0]: (r[1], r[2])
        for r in conn.execute("SELECT trip_id, route_id, direction_id FROM static_trips")
    }
    return route_ids, trips
