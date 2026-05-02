from __future__ import annotations

import os
from datetime import date

import pytest

from headway.differ import SnapshotDiffer
from headway.models import Event, StopObs, TripSnapshot
from headway.simulator import simulate

DB_URL = os.environ.get("HEADWAY_TEST_DATABASE_URL")


def sim_events(days: int = 1, start: date = date(2026, 12, 7), interval: int = 30) -> list[Event]:
    differ = SnapshotDiffer()
    out: list[Event] = []
    for ts, trips in simulate(start, days, interval):
        out.extend(differ.diff(ts, trips))
    return out


@pytest.fixture(scope="session")
def one_day_events() -> list[Event]:
    return sim_events(1)


def trip(
    trip_id: str, stops: list[tuple[int, int, int]], route: str = "U8", start_date: str = "20261207"
) -> TripSnapshot:
    """stops: (stop_sequence, predicted_time, delay)."""
    return TripSnapshot(
        trip_id=trip_id,
        start_date=start_date,
        route_id=route,
        direction_id=0,
        stops=tuple(
            StopObs(seq, f"s{seq}", arrival_time=t, arrival_delay=d) for seq, t, d in stops
        ),
    )


@pytest.fixture
def db_url() -> str:
    if not DB_URL:
        pytest.skip("set HEADWAY_TEST_DATABASE_URL to run database tests")
    return DB_URL
