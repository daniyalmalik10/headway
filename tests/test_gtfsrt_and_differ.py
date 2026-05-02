from google.transit import gtfs_realtime_pb2 as pb

from headway.differ import SnapshotDiffer
from headway.gtfsrt import build_feed, parse_feed
from headway.models import Event

from .conftest import trip


def test_roundtrip_and_route_filter():
    trips = [trip("a", [(1, 100, 0), (2, 200, 30)]), trip("b", [(1, 100, 0)], route="BUS")]
    parsed = parse_feed(build_feed(1000, trips), keep_route=lambda r: r == "U8")
    assert parsed.feed_ts == 1000
    assert [t.trip_id for t in parsed.trips] == ["a"]
    assert parsed.trips[0] == trips[0]
    assert parsed.entities_total == 2


def test_static_index_fills_missing_route_and_skips_no_data():
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = 50
    ent = msg.entity.add(id="1")
    ent.trip_update.trip.trip_id = "t1"
    ent.trip_update.trip.start_date = "20261207"
    s = ent.trip_update.stop_time_update.add(stop_sequence=3, stop_id="x")
    s.arrival.time, s.arrival.delay = 500, 60
    nd = ent.trip_update.stop_time_update.add(stop_sequence=4, stop_id="y")
    nd.schedule_relationship = pb.TripUpdate.StopTimeUpdate.NO_DATA
    ent.trip_update.stop_time_update.add(stop_id="z")  # no sequence: dropped
    parsed = parse_feed(msg.SerializeToString(), lambda r: True, {"t1": ("U2", 1)})
    (t,) = parsed.trips
    assert (t.route_id, t.direction_id) == ("U2", 1)
    assert [s.stop_sequence for s in t.stops] == [3]
    assert t.stops[0].scheduled_time == 440


def test_trip_without_route_is_counted_not_kept():
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = 1
    msg.entity.add(id="1").trip_update.trip.trip_id = "unknown"
    parsed = parse_feed(msg.SerializeToString(), lambda r: True)
    assert parsed.trips == () and parsed.trips_without_route == 1


def test_differ_emits_only_changes():
    d = SnapshotDiffer()
    a, b = trip("a", [(1, 100, 0)]), trip("b", [(1, 160, 0)])
    first = d.diff(10, [a, b])
    assert [e.type for e in first] == ["heartbeat", "trip_upserted", "trip_upserted"]
    assert d.diff(20, [a, b]) == [Event.heartbeat(20)]
    a2 = trip("a", [(1, 130, 30)])
    third = d.diff(30, [a2])
    assert [(e.type, e.trip_key) for e in third] == [
        ("heartbeat", None),
        ("trip_upserted", ("a", "20261207")),
        ("trip_removed", ("b", "20261207")),
    ]


def test_differ_drops_stale_and_duplicate_snapshots():
    d = SnapshotDiffer()
    d.diff(100, [])
    assert d.diff(100, []) == [] and d.diff(90, []) == []
    assert d.stale_snapshots == 2


def test_event_payload_roundtrip():
    e = Event.upserted(5, trip("a", [(1, 100, 0)]))
    assert Event.from_payload(e.to_payload()) == e
    r = Event.removed(6, ("a", "20261207"))
    assert Event.from_payload(r.to_payload()) == r
