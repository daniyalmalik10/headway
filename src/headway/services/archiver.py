"""Archiver service: copy the event log to Parquet, then let Postgres forget it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from headway import archive, eventlog, metrics
from headway.config import Settings

log = logging.getLogger("headway.archiver")
CONSUMER = "archiver"


class Archiver:
    def __init__(self, conn: Any, settings: Settings):
        self.conn = conn
        self.settings = settings
        self.offset, _ = eventlog.load_offset(conn, CONSUMER)
        self.buffer: list[archive.RawRow] = []
        self.last_flush = time.monotonic()

    def step(self) -> int:
        rows = eventlog.read_raw_after(self.conn, self._read_from(), 5000)
        self.buffer.extend(rows)
        due = len(self.buffer) >= self.settings.archive_flush_events or (
            self.buffer
            and time.monotonic() - self.last_flush >= self.settings.archive_flush_seconds
        )
        if due:
            self.flush()
        return len(rows)

    def _read_from(self) -> int:
        return self.buffer[-1][0] if self.buffer else self.offset

    def flush(self) -> None:
        if not self.buffer:
            return
        files = archive.write_rows(self.settings.archive_dir, self.buffer)
        last = self.buffer[-1][0]
        with self.conn.transaction():
            eventlog.save_offset(self.conn, CONSUMER, last, None)
        metrics.ARCHIVE_FILES.inc(len(files))
        log.info("archived %d events into %d files (to seq %d)", len(self.buffer), len(files), last)
        self.offset, self.buffer, self.last_flush = last, [], time.monotonic()


async def run(settings: Settings, conn: Any, stop: asyncio.Event | None = None) -> None:
    arc = Archiver(conn, settings)
    stop = stop or asyncio.Event()
    last_prune = 0.0
    try:
        while not stop.is_set():
            n = arc.step()
            metrics.CONSUMER_LAG.labels(CONSUMER).set(eventlog.head_seq(conn) - arc.offset)
            if time.monotonic() - last_prune > 3600:
                pruned = eventlog.prune(conn, settings.event_retention_days)
                if pruned:
                    log.info("pruned %d archived events from postgres", pruned)
                last_prune = time.monotonic()
            if n == 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5.0)
    finally:
        arc.flush()  # graceful shutdown keeps the archive current
