"""Integration tests against a real Postgres (set HEADWAY_TEST_DATABASE_URL)."""

from __future__ import annotations

import pytest

from headway import eventlog
from headway.config import Settings
from headway.core import Pipeline
from headway.gtfsrt import build_feed
from headway.models import Arrival
from headway.services.ingest import Ingestor
from headway.services.processor import Processor
from headway.simulator import static_metadata
from headway.static_gtfs import store

from .conftest import sim_events

TABLES = "events, consumer_offsets, arrivals, trip_state, incidents, predictions"


@pytest.fixture
def conn(db_url):
    c = eventlog.connect(db_url)
    eventlog.migrate(c)
    c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY")
    store(c, static_metadata())
    yield c
    c.close()


@pytest.fixture
def settings(db_url, tmp_path):
    return Settings(
        database_url=db_url, processor_batch_size=400, scorecard_path=tmp_path / "s.json"
    )


def _arrivals(conn):
    return conn.execute(
        "SELECT trip_id, start_date, stop_sequence, actual_ts, method FROM arrivals "
        "ORDER BY trip_id, start_date, stop_sequence"
    ).fetchall()


def test_processor_is_exactly_once_across_crashes(conn, settings):
    events = sim_events(1, interval=60)[:6000]
    with conn.transaction():
        eventlog.append(conn, events)

    expected = sorted(
        (o.trip_id, o.start_date, o.stop_sequence, o.actual_ts, o.method)
        for o in Pipeline.create(settings.finalize_grace_s).process_all(events)
        if isinstance(o, Arrival)
    )

    proc = Processor(conn, settings)
    crashes, step = 0, 0
    while True:
        step += 1
        # Every third batch, crash after outputs are written but before commit.
        if step % 3 == 0 and crashes < 5:
            original = eventlog.save_offset

            def boom(*a, **k):
                raise RuntimeError("simulated crash")

            eventlog.save_offset = boom  # type: ignore[assignment]
            try:
                with pytest.raises(RuntimeError):
                    proc.step()
            finally:
                eventlog.save_offset = original  # type: ignore[assignment]
            crashes += 1
            proc = Processor(conn, settings)  # restart: reload offset + checkpoint
            continue
        if proc.step() == 0:
            break
    assert crashes == 5
    assert [tuple(r) for r in _arrivals(conn)] == expected
    seq, ckpt = eventlog.load_offset(conn, "processor")
    assert seq == len(events) and ckpt is not None


def test_ingest_appends_change_events(conn):
    from datetime import date

    from headway.simulator import simulate

    ing = Ingestor(conn, {"sim-u1", "sim-s1"}, {})
    snaps = list(simulate(date(2026, 12, 7), 1, 60))[200:205]
    total = sum(ing.handle_body(build_feed(ts, trips)) for ts, trips in snaps)
    assert total == eventlog.head_seq(conn)
    assert ing.handle_body(build_feed(*snaps[-1])) == 0  # stale copy appends nothing


def test_writer_lock_is_exclusive(conn, db_url):
    other = eventlog.connect(db_url)
    try:
        assert eventlog.try_acquire_writer_lock(conn)
        assert not eventlog.try_acquire_writer_lock(other)
    finally:
        other.close()


def test_api_endpoints(conn, settings):
    from fastapi.testclient import TestClient

    from headway.api.app import create_app

    events = sim_events(1, interval=60)[:5000]
    with conn.transaction():
        eventlog.append(conn, events)
    proc = Processor(conn, settings)
    while proc.step():
        pass
    settings.scorecard_path.write_text('{"overall": {"n": 1}}')
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        lines = client.get("/api/lines").json()
        assert {ln["route_id"] for ln in lines} == {"sim-u1", "sim-s1"}
        m = client.get("/api/lines/sim-u1/marey", params={"minutes": 120}).json()
        assert len(m["stops"]) == 14 and m["trips"]
        assert all(p[0] < 14 for t in m["trips"] for p in t["actual"])
        assert client.get("/api/lines/nope/marey").status_code == 404
        assert client.get("/api/incidents", params={"active": False}).status_code == 200
        assert client.get("/api/scorecard").json()["overall"]["n"] == 1
        assert "headway_http_requests_total" in client.get("/metrics").text
