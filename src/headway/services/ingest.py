"""Ingest service: poll the feed, diff snapshots, append change events."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from google.protobuf.message import DecodeError

from headway import eventlog, metrics
from headway.config import Settings
from headway.differ import SnapshotDiffer
from headway.gtfsrt import parse_feed
from headway.poller import Backoff, FeedClient, RateLimiter
from headway.static_gtfs import load_index

log = logging.getLogger("headway.ingest")


class Ingestor:
    """Glue between poller, parser, differ and log. Holds no business logic."""

    def __init__(
        self, conn: Any, route_ids: set[str], static_trips: dict[str, tuple[str, int | None]]
    ):
        self.conn = conn
        self.route_ids = route_ids
        self.static_trips = static_trips
        self.differ = SnapshotDiffer()

    def handle_body(self, body: bytes) -> int:
        metrics.FEED_BYTES.observe(len(body))
        try:
            parsed = parse_feed(body, self.route_ids.__contains__, self.static_trips)
        except DecodeError:
            # A corrupt body must not kill the poller; skip it and count it.
            metrics.FEED_FETCH.labels("parse_error").inc()
            log.warning("could not decode feed body (%d bytes)", len(body))
            return 0
        metrics.FEED_HEADER_AGE.set(time.time() - parsed.feed_ts)
        metrics.FEED_TRIPS.set(len(parsed.trips))
        metrics.FEED_ENTITIES.set(parsed.entities_total)
        before = self.differ.stale_snapshots
        events = self.differ.diff(parsed.feed_ts, parsed.trips)
        if self.differ.stale_snapshots > before:
            metrics.STALE_SNAPSHOTS.inc()
            return 0
        with self.conn.transaction():
            eventlog.append(self.conn, events)
        for e in events:
            metrics.EVENTS_APPENDED.labels(e.type).inc()
        return len(events)


async def run(settings: Settings, conn: Any, stop: asyncio.Event | None = None) -> None:
    if not eventlog.try_acquire_writer_lock(conn):
        raise SystemExit("another ingest process holds the writer lock; refusing to start")
    route_ids, static_trips = load_index(conn)
    if not route_ids:
        raise SystemExit("no routes loaded; run `headway load-static` (or `--sim`) first")
    log.info("ingest starting: %d rail routes, %d static trips", len(route_ids), len(static_trips))
    ing = Ingestor(conn, route_ids, static_trips)
    client = FeedClient(settings.feed_url, settings.user_agent, settings.request_timeout_s)
    limiter = RateLimiter(settings.max_requests_per_minute)
    # Cap at 120 s so recovery after an upstream outage stays inside the 90 s
    # freshness SLO window plus one retry.
    backoff = Backoff(base_s=max(settings.poll_interval_s, limiter.min_interval), cap_s=120)
    stop = stop or asyncio.Event()
    try:
        while not stop.is_set():
            await limiter.wait()
            res = await client.fetch()
            metrics.FEED_FETCH.labels(res.error or res.status).inc()
            wait = settings.poll_interval_s
            if res.status == "ok" and res.body is not None:
                # Database errors propagate on purpose: the process exits, the
                # container restarts, and the new process re-takes the writer
                # lock. Retrying on a dead connection would silently lose the
                # lock and let a second ingest start (found by the chaos drill).
                n = ing.handle_body(res.body)
                backoff.reset()
                log.debug("appended %d events", n)
            elif res.status == "not_modified":
                backoff.reset()
            else:
                wait = backoff.next_delay(res.retry_after)
                log.warning("fetch failed (%s); retrying in %.0fs", res.error, wait)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait)
    finally:
        await client.aclose()
