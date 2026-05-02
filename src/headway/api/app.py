"""Read-only HTTP API and SSE stream.

The API never computes anything the processor already computed; it reads
Postgres. Windows are relative to the newest feed time in the database rather
than the wall clock, so the same page works live, on the simulator, and on a
replayed day.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from headway import metrics
from headway.config import Settings, get_settings

log = logging.getLogger("headway.api")
STATIC = Path(__file__).parent / "static"


class Broadcaster:
    """One DB poller fanning out to many SSE clients.

    Each client gets a bounded queue. A slow client loses its oldest messages
    instead of slowing everyone else down or growing memory without limit;
    drops are counted in a metric. That is the backpressure policy.
    """

    def __init__(self, pool: AsyncConnectionPool, interval_s: float = 2.0, queue_size: int = 64):
        self.pool = pool
        self.interval_s = interval_s
        self.queue_size = queue_size
        self.clients: set[asyncio.Queue[str]] = set()
        self._cursor = 0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(self.queue_size)
        self.clients.add(q)
        metrics.SSE_CLIENTS.set(len(self.clients))
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self.clients.discard(q)
        metrics.SSE_CLIENTS.set(len(self.clients))

    def publish(self, msg: str) -> None:
        for q in list(self.clients):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                metrics.SSE_DROPPED.inc()
            q.put_nowait(msg)

    async def _loop(self) -> None:
        while True:
            try:
                async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT * FROM incidents WHERE last_ts > %s ORDER BY last_ts LIMIT 200",
                        (self._cursor,),
                    )
                    rows = await cur.fetchall()
                    await cur.execute("SELECT max(last_feed_ts) AS t FROM trip_state")
                    head = (await cur.fetchone() or {}).get("t")
                for r in rows:
                    self._cursor = max(self._cursor, r["last_ts"])
                    self.publish(f"event: incident\ndata: {json.dumps(r, default=str)}\n\n")
                tick = json.dumps({"feed_ts": head, "server_ts": int(time.time())})
                self.publish(f"event: tick\ndata: {tick}\n\n")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("broadcaster poll failed")
            await asyncio.sleep(self.interval_s)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    pool = AsyncConnectionPool(settings.database_url, min_size=1, max_size=5, open=False)
    broadcaster = Broadcaster(pool)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await pool.open()
        broadcaster.start()
        yield
        await broadcaster.stop()
        await pool.close()

    app = FastAPI(title="Headway", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def count_requests(request: Request, call_next):  # type: ignore[no-untyped-def]
        try:
            response = await call_next(request)
        except Exception:
            metrics.HTTP_REQUESTS.labels(_route(request), "5xx").inc()
            raise
        metrics.HTTP_REQUESTS.labels(_route(request), f"{response.status_code // 100}xx").inc()
        return response

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, args)
            return await cur.fetchall()

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        rows = await fetch(
            "SELECT consumer, seq, extract(epoch FROM now() - updated_at)::int AS age_s"
            " FROM consumer_offsets"
        )
        return {"status": "ok", "consumers": rows}

    @app.get("/metrics")
    async def prom() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/lines")
    async def lines() -> list[dict[str, Any]]:
        return await fetch(
            """SELECT r.route_id, r.short_name, r.route_type, r.color,
                      array_agg(p.direction_id ORDER BY p.direction_id) AS directions
               FROM routes r JOIN route_patterns p USING (route_id)
               GROUP BY r.route_id ORDER BY r.short_name"""
        )

    @app.get("/api/lines/{route_id}/marey")
    async def marey(
        route_id: str,
        direction: int = 0,
        minutes: int = Query(60, ge=5, le=240),
        at: int | None = Query(None, description="window end (unix s); default newest feed time"),
    ) -> dict[str, Any]:
        pat = await fetch(
            "SELECT stop_ids FROM route_patterns WHERE route_id=%s AND direction_id=%s",
            route_id,
            direction,
        )
        if not pat:
            raise HTTPException(404, "unknown route/direction")
        stop_ids: list[str] = pat[0]["stop_ids"]
        names = {
            r["stop_id"]: r["name"]
            for r in await fetch(
                "SELECT stop_id, name FROM stops WHERE stop_id = ANY(%s)", stop_ids
            )
        }
        if at is None:
            head = await fetch(
                "SELECT max(actual_ts) AS t FROM arrivals WHERE route_id=%s AND direction_id=%s",
                route_id,
                direction,
            )
            at = head[0]["t"] or int(time.time())
        start = at - minutes * 60
        idx = {s: i for i, s in enumerate(stop_ids)}
        arr = await fetch(
            """SELECT trip_id, start_date, stop_id, actual_ts, scheduled_ts, delay_s FROM arrivals
               WHERE route_id=%s AND direction_id=%s AND actual_ts BETWEEN %s AND %s
               ORDER BY trip_id, actual_ts""",
            route_id,
            direction,
            start,
            at,
        )
        trips: dict[str, dict[str, Any]] = {}
        for a in arr:
            if a["stop_id"] not in idx:
                continue
            t = trips.setdefault(
                a["trip_id"], {"trip_id": a["trip_id"], "actual": [], "predicted": []}
            )
            t["actual"].append([idx[a["stop_id"]], a["actual_ts"], a["delay_s"]])
        live = await fetch(
            "SELECT trip_id, upcoming FROM trip_state WHERE route_id=%s AND direction_id=%s",
            route_id,
            direction,
        )
        for row in live:
            ups = (
                row["upcoming"]
                if isinstance(row["upcoming"], list)
                else json.loads(row["upcoming"])
            )
            pts = [
                [idx[u["stop_id"]], u["t"], u["delay"]]
                for u in ups
                if u["stop_id"] in idx and u["t"]
            ]
            if pts:
                t = trips.setdefault(
                    row["trip_id"], {"trip_id": row["trip_id"], "actual": [], "predicted": []}
                )
                t["predicted"] = pts
        incidents = await fetch(
            """SELECT * FROM incidents WHERE route_id=%s AND direction_id=%s
               AND last_ts >= %s AND opened_ts <= %s ORDER BY opened_ts""",
            route_id,
            direction,
            start,
            at,
        )
        return {
            "route_id": route_id,
            "direction": direction,
            "window": [start, at],
            "stops": [{"stop_id": s, "name": names.get(s, s)} for s in stop_ids],
            "trips": list(trips.values()),
            "incidents": incidents,
        }

    @app.get("/api/incidents")
    async def incidents(
        active: bool = True, limit: int = Query(50, le=500)
    ) -> list[dict[str, Any]]:
        where = "WHERE closed_ts IS NULL" if active else ""
        return await fetch(f"SELECT * FROM incidents {where} ORDER BY last_ts DESC LIMIT %s", limit)

    @app.get("/api/trips/{trip_id}/predictions")
    async def predictions(trip_id: str) -> list[dict[str, Any]]:
        return await fetch(
            "SELECT * FROM predictions WHERE trip_id=%s ORDER BY start_date DESC, stop_sequence",
            trip_id,
        )

    @app.get("/api/scorecard")
    async def scorecard() -> dict[str, Any]:
        p = settings.scorecard_path
        if not p.exists():
            raise HTTPException(404, "no scorecard yet; run `headway backtest`")
        return json.loads(p.read_text())  # type: ignore[no-any-return]

    @app.get("/api/stream")
    async def stream(request: Request) -> StreamingResponse:
        q = broadcaster.subscribe()

        async def gen() -> AsyncIterator[str]:
            try:
                yield "retry: 5000\n\n"
                while not await request.is_disconnected():
                    try:
                        yield await asyncio.wait_for(q.get(), timeout=15)
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                broadcaster.unsubscribe(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.state.broadcaster = broadcaster
    return app


def _route(request: Request) -> str:
    r = request.scope.get("route")
    return getattr(r, "path", "unmatched")
