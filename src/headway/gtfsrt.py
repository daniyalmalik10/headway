"""Parse a GTFS-Realtime FeedMessage into TripSnapshots.

Only TripUpdates are used (the VBB feed publishes no VehiclePositions).
Filtering to rail happens here so the rest of the system never sees buses.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from google.transit import gtfs_realtime_pb2 as pb

from headway.models import StopObs, TripSnapshot

_SKIPPED = pb.TripUpdate.StopTimeUpdate.SKIPPED
_NO_DATA = pb.TripUpdate.StopTimeUpdate.NO_DATA
_CANCELED = pb.TripDescriptor.CANCELED


@dataclass(frozen=True, slots=True)
class ParsedFeed:
    feed_ts: int
    trips: tuple[TripSnapshot, ...]
    entities_total: int  # before filtering, for coverage metrics
    trips_without_route: int


# Maps trip_id -> (route_id, direction_id) from static GTFS, used when the
# realtime TripDescriptor lacks route_id or direction_id.
StaticTripIndex = Mapping[str, tuple[str, int | None]]


def parse_feed(
    data: bytes,
    keep_route: Callable[[str], bool],
    static_trips: StaticTripIndex | None = None,
) -> ParsedFeed:
    msg = pb.FeedMessage()
    msg.ParseFromString(data)
    static_trips = static_trips or {}
    trips: list[TripSnapshot] = []
    no_route = 0
    for ent in msg.entity:
        if not ent.HasField("trip_update"):
            continue
        tu = ent.trip_update
        td = tu.trip
        route_id = td.route_id or None
        direction = td.direction_id if td.HasField("direction_id") else None
        if (route_id is None or direction is None) and td.trip_id in static_trips:
            s_route, s_dir = static_trips[td.trip_id]
            route_id = route_id or s_route
            direction = direction if direction is not None else s_dir
        if route_id is None:
            no_route += 1
            continue
        if not keep_route(route_id):
            continue
        stops: list[StopObs] = []
        for stu in tu.stop_time_update:
            if stu.schedule_relationship == _NO_DATA:
                continue
            if not stu.HasField("stop_sequence"):
                # Without a sequence we cannot order or key the stop reliably.
                continue
            arr = stu.arrival if stu.HasField("arrival") else None
            dep = stu.departure if stu.HasField("departure") else None
            stops.append(
                StopObs(
                    stop_sequence=stu.stop_sequence,
                    stop_id=stu.stop_id,
                    arrival_time=arr.time if arr is not None and arr.HasField("time") else None,
                    arrival_delay=arr.delay if arr is not None and arr.HasField("delay") else None,
                    departure_time=dep.time if dep is not None and dep.HasField("time") else None,
                    departure_delay=dep.delay
                    if dep is not None and dep.HasField("delay")
                    else None,
                    skipped=stu.schedule_relationship == _SKIPPED,
                )
            )
        stops.sort(key=lambda s: s.stop_sequence)
        trips.append(
            TripSnapshot(
                trip_id=td.trip_id,
                start_date=td.start_date,
                route_id=route_id,
                direction_id=direction,
                stops=tuple(stops),
                canceled=td.schedule_relationship == _CANCELED,
            )
        )
    trips.sort(key=lambda t: t.key)
    return ParsedFeed(
        feed_ts=int(msg.header.timestamp),
        trips=tuple(trips),
        entities_total=len(msg.entity),
        trips_without_route=no_route,
    )


def build_feed(feed_ts: int, trips: list[TripSnapshot]) -> bytes:
    """Inverse of parse_feed, used by the simulator and tests."""
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.incrementality = pb.FeedHeader.FULL_DATASET
    msg.header.timestamp = feed_ts
    for t in trips:
        ent = msg.entity.add()
        ent.id = f"{t.trip_id}:{t.start_date}"
        td = ent.trip_update.trip
        td.trip_id = t.trip_id
        td.start_date = t.start_date
        td.route_id = t.route_id
        if t.direction_id is not None:
            td.direction_id = t.direction_id
        if t.canceled:
            td.schedule_relationship = _CANCELED
        for s in t.stops:
            stu = ent.trip_update.stop_time_update.add()
            stu.stop_sequence = s.stop_sequence
            stu.stop_id = s.stop_id
            if s.skipped:
                stu.schedule_relationship = _SKIPPED
            if s.arrival_time is not None:
                stu.arrival.time = s.arrival_time
            if s.arrival_delay is not None:
                stu.arrival.delay = s.arrival_delay
            if s.departure_time is not None:
                stu.departure.time = s.departure_time
            if s.departure_delay is not None:
                stu.departure.delay = s.departure_delay
    return msg.SerializeToString()
