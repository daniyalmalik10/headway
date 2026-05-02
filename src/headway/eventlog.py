"""A durable, ordered event log on Postgres.

Why not Kafka? See docs/adr/0001-postgres-event-log.md. In short: one producer
writing a few events per second does not need a broker, and keeping the log in
the same database as the outputs lets a consumer commit its outputs, its new
offset and its state checkpoint in ONE transaction. That is exactly-once
processing without any distributed-transaction machinery.

Ordering caveat: BIGSERIAL values are allocated before commit, so with several
concurrent writers a reader could see seq 11 before seq 10 commits and skip it.
Headway has exactly one writer (ingest) committing sequentially, and ingest
takes an advisory lock at start-up so a second copy cannot run by accident.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from headway.models import Event

INGEST_LOCK_ID = 7_142_001


def connect(url: str, autocommit: bool = True) -> psycopg.Connection[Any]:
    return psycopg.connect(url, autocommit=autocommit)


def migrate(conn: psycopg.Connection[Any]) -> None:
    sql = resources.files("headway").joinpath("schema.sql").read_text()
    with conn.transaction():
        conn.execute(sql)


def try_acquire_writer_lock(conn: psycopg.Connection[Any]) -> bool:
    row = conn.execute("SELECT pg_try_advisory_lock(%s)", (INGEST_LOCK_ID,)).fetchone()
    return bool(row and row[0])


def append(conn: psycopg.Connection[Any], events: Sequence[Event]) -> int:
    """Append events in order inside the caller's transaction. Returns count."""
    if not events:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO events (feed_ts, type, payload) VALUES (%s, %s, %s)",
            [(e.feed_ts, e.type, Jsonb(e.to_payload())) for e in events],
        )
    return len(events)


@dataclass(frozen=True)
class LogRecord:
    seq: int
    event: Event


def read_after(conn: psycopg.Connection[Any], seq: int, limit: int) -> list[LogRecord]:
    rows = conn.execute(
        "SELECT seq, payload FROM events WHERE seq > %s ORDER BY seq LIMIT %s", (seq, limit)
    ).fetchall()
    return [LogRecord(r[0], Event.from_payload(_as_dict(r[1]))) for r in rows]


def read_raw_after(
    conn: psycopg.Connection[Any], seq: int, limit: int
) -> list[tuple[int, int, str, str]]:
    """(seq, feed_ts, type, payload_json) without decoding; used by the archiver."""
    rows = conn.execute(
        "SELECT seq, feed_ts, type, payload::text FROM events WHERE seq > %s ORDER BY seq LIMIT %s",
        (seq, limit),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


def head_seq(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()
    return int(row[0]) if row else 0


def load_offset(conn: psycopg.Connection[Any], consumer: str) -> tuple[int, dict[str, Any] | None]:
    row = conn.execute(
        "SELECT seq, checkpoint FROM consumer_offsets WHERE consumer = %s", (consumer,)
    ).fetchone()
    if row is None:
        return 0, None
    return int(row[0]), _as_dict(row[1]) if row[1] is not None else None


def save_offset(
    conn: psycopg.Connection[Any], consumer: str, seq: int, checkpoint: dict[str, Any] | None
) -> None:
    conn.execute(
        """
        INSERT INTO consumer_offsets (consumer, seq, checkpoint, updated_at)
        VALUES (%s, %s, %s, now())
        ON CONFLICT (consumer) DO UPDATE
          SET seq = EXCLUDED.seq, checkpoint = EXCLUDED.checkpoint, updated_at = now()
        """,
        (consumer, seq, Jsonb(checkpoint) if checkpoint is not None else None),
    )


def prune(conn: psycopg.Connection[Any], retention_days: int) -> int:
    """Delete events every consumer has passed and that are older than retention."""
    row = conn.execute(
        """
        WITH safe AS (SELECT coalesce(min(seq), 0) AS s FROM consumer_offsets)
        DELETE FROM events
        WHERE seq <= (SELECT s FROM safe)
          AND appended_at < now() - make_interval(days => %s)
        """,
        (retention_days,),
    )
    return row.rowcount or 0


def _as_dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else json.loads(v)
