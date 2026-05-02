"""A fake VBB endpoint that serves simulated GTFS-RT in real time.

Used by `docker compose --profile sim` and by the chaos drill. Timestamps are
shifted so simulated trains run on the wall clock, which keeps freshness
metrics and SLOs meaningful. Faults can be injected with environment variables:

  HEADWAY_SIM_ERROR_RATE   share of requests answered with HTTP 503
  HEADWAY_SIM_STALE_RATE   share answered with the previous (stale) snapshot
  HEADWAY_SIM_SLOW_RATE    share that hang for 30 s (client timeout)
  HEADWAY_SIM_OUTAGE_FILE  while this file exists, every request gets 503
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import random
import time
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, Request, Response

from headway.gtfsrt import build_feed
from headway.models import TripSnapshot
from headway.simulator import BERLIN, DEFAULT_LINES, SimTrip, _snapshot_for, simulate_line_day


def _shift(trip: SimTrip, offset: int) -> SimTrip:
    return replace(
        trip,
        sched_arr=[t + offset for t in trip.sched_arr],
        act_arr=[t + offset for t in trip.act_arr],
        act_dep=[t + offset for t in trip.act_dep],
    )


def create_app(seed: int = 7) -> FastAPI:
    ref = date(2026, 12, 7)  # a Monday, so the timetable has rush hours
    now = int(time.time())
    local = datetime.fromtimestamp(now, BERLIN)
    # Align the reference day's clock time with now, so 08:15 in Berlin shows
    # the simulated 08:15. Outside 05:00-23:00 fall back to the 08:00 rush.
    seconds = local.hour * 3600 + local.minute * 60 + local.second
    if not 5 * 3600 + 1800 <= seconds <= 22 * 3600:
        seconds = 8 * 3600
    ref_moment = int(datetime(ref.year, ref.month, ref.day, tzinfo=BERLIN).timestamp()) + seconds
    offset = now - ref_moment
    trips = [_shift(t, offset) for ln in DEFAULT_LINES for t in simulate_line_day(ln, ref, seed)]
    # Repeat the day so a long-running demo never runs out of trains.
    trips += [_shift(t, 86400) for t in trips]
    rng = random.Random(seed)
    app = FastAPI(title="Headway simulated feed")
    state: dict[str, bytes | None] = {"last": None}

    def rate(name: str) -> float:
        return float(os.environ.get(name, "0") or 0)

    @app.get("/data")
    async def data(request: Request) -> Response:
        outage = os.environ.get("HEADWAY_SIM_OUTAGE_FILE")
        if (outage and Path(outage).exists()) or rng.random() < rate("HEADWAY_SIM_ERROR_RATE"):
            return Response(status_code=503, headers={"Retry-After": "20"})
        if rng.random() < rate("HEADWAY_SIM_SLOW_RATE"):
            await asyncio.sleep(30)
        if state["last"] is not None and rng.random() < rate("HEADWAY_SIM_STALE_RATE"):
            body = state["last"]
        else:
            t = int(time.time())
            snaps: list[TripSnapshot] = [
                s for tr in trips if (s := _snapshot_for(tr, t)) is not None
            ]
            body = build_feed(t, snaps)
            state["last"] = body
        etag = '"' + hashlib.blake2b(body, digest_size=8).hexdigest() + '"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304)
        return Response(body, media_type="application/x-protobuf", headers={"ETag": etag})

    return app
