"""The static demo shows what the API would have shown at each moment."""

import json
from datetime import date

import pytest

from headway import archive, cli, eventlog
from headway.config import Settings
from headway.demo import LOOKAHEAD_S, berlin_ts, export_demo, load_static
from headway.services.processor import Processor
from headway.simulator import static_metadata
from headway.static_gtfs import store

DAY = date(2026, 12, 7)
START, END = berlin_ts(DAY, "07:00"), berlin_ts(DAY, "08:00")


def sim_static(rename: str = "sim-") -> dict:
    m = static_metadata()
    return {
        "lines": [
            {**r, "route_id": r["route_id"].replace("sim-", rename), "directions": [0]}
            for r in m["routes"]
        ],
        "patterns": {(p["route_id"], p["direction_id"]): p["stop_ids"] for p in m["patterns"]},
        "names": {s["stop_id"]: s["name"] for s in m["stops"]},
    }


def read(path):
    return json.loads(path.read_text())


def test_export_writes_one_frame_every_five_minutes(one_day_events, tmp_path):
    card = {"overall": {"n": 1}}
    meta = export_demo(one_day_events, sim_static(), DAY, START, END, tmp_path, card)

    assert read(tmp_path / "meta.json") == meta
    assert (meta["source"], meta["date"]) == ("simulator", "2026-12-07")
    assert meta["default_route"] == "sim-u1"  # the busiest line
    assert {ln["route_id"] for ln in read(tmp_path / "lines.json")} == {"sim-u1", "sim-s1"}
    assert read(tmp_path / "scorecard.json") == card
    assert {p.name for p in (tmp_path / "marey").iterdir()} == {"sim-u1-0.json", "sim-s1-0.json"}
    frames = read(tmp_path / "marey" / "sim-u1-0.json")["frames"]
    assert [f["window"][1] for f in frames] == list(range(START, END + 1, 300))


def test_frames_do_not_know_the_future(one_day_events, tmp_path):
    export_demo(one_day_events, sim_static(), DAY, START, END, tmp_path)
    for f in read(tmp_path / "marey" / "sim-u1-0.json")["frames"]:
        start, at = f["window"]
        actual = [p[1] for t in f["trips"] for p in t["actual"]]
        predicted = [p[1] for t in f["trips"] for p in t["predicted"]]
        assert actual and start <= min(actual) and max(actual) <= at
        assert predicted and max(predicted) <= at + LOOKAHEAD_S
        assert all(i["opened_ts"] <= at and i["last_ts"] <= at for i in f["incidents"])


def test_only_real_routes_are_labelled_vbb(one_day_events, tmp_path):
    static = sim_static(rename="")
    assert export_demo(one_day_events, static, DAY, START, END, tmp_path)["source"] == "vbb"
    static["lines"][0]["route_id"] = "sim-u1"
    with pytest.raises(ValueError, match="either VBB or simulator"):
        export_demo(one_day_events, static, DAY, START, END, tmp_path)


def test_refuses_periods_the_archive_does_not_cover(one_day_events, tmp_path):
    with pytest.raises(ValueError, match="does not cover"):
        export_demo([], sim_static(), DAY, START, END, tmp_path)
    half = [e for e in one_day_events if e.feed_ts < START + 1200]
    with pytest.raises(ValueError, match="does not cover"):
        export_demo(half, sim_static(), DAY, START, END, tmp_path)
    with pytest.raises(ValueError, match="after the start"):
        export_demo(one_day_events, sim_static(), DAY, END, START, tmp_path)
    assert not list(tmp_path.iterdir())


def test_cli_frame_equals_the_api_response(db_url, one_day_events, tmp_path, monkeypatch):
    """Export through the CLI, then ask the API for the same moment."""
    from fastapi.testclient import TestClient

    from headway.api.app import create_app

    conn = eventlog.connect(db_url)
    eventlog.migrate(conn)
    conn.execute(
        "TRUNCATE events, consumer_offsets, arrivals, trip_state, incidents RESTART IDENTITY"
    )
    store(conn, static_metadata())
    # 18:00 is inside the evening peak, so there are incidents to compare as well.
    at = berlin_ts(DAY, "18:00")
    settings = Settings(database_url=db_url, scorecard_path=tmp_path / "none.json")
    with conn.transaction():
        eventlog.append(conn, [e for e in one_day_events if e.feed_ts <= at])
    proc = Processor(conn, settings)
    while proc.step():
        pass
    archive.write_events(tmp_path / "arc", one_day_events)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    args = ["--date", "2026-12-07", "--start", "17:00", "--end", "18:00"]
    out = tmp_path / "demo"
    cli.main(["export-demo", *args, "--archive", str(tmp_path / "arc"), "--out", str(out)])

    def by_trip(doc):
        trips = {
            t["trip_id"]: (t["actual"], [p for p in t["predicted"] if p[1] <= at + LOOKAHEAD_S])
            for t in doc["trips"]
        }
        return {k: v for k, v in trips.items() if v != ([], [])}

    with TestClient(create_app(settings)) as client:
        assert read(out / "lines.json") == client.get("/api/lines").json()
        for route in ("sim-u1", "sim-s1"):
            live = client.get(f"/api/lines/{route}/marey", params={"at": at}).json()
            frame = read(out / "marey" / f"{route}-0.json")["frames"][-1]
            assert by_trip(frame) == by_trip(live)
            for key in ("route_id", "direction", "window", "stops", "incidents"):
                assert frame[key] == live[key], key
    assert load_static(conn)["patterns"].keys() == {("sim-u1", 0), ("sim-s1", 0)}
    conn.close()
