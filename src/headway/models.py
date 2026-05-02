"""Core data types.

Everything here is plain, immutable data. The pure core (differ, state engine,
anomaly detector) only ever sees these types, never I/O or the wall clock.
All times are integer Unix seconds; "feed time" is the GTFS-RT header timestamp.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

TripKey = tuple[str, str]  # (trip_id, start_date YYYYMMDD)


@dataclass(frozen=True, slots=True)
class StopObs:
    """One StopTimeUpdate as published by VBB at a given feed time."""

    stop_sequence: int
    stop_id: str
    arrival_time: int | None = None
    arrival_delay: int | None = None
    departure_time: int | None = None
    departure_delay: int | None = None
    skipped: bool = False

    @property
    def predicted_time(self) -> int | None:
        """Best predicted arrival at this stop (arrival, else departure)."""
        if self.arrival_time is not None:
            return self.arrival_time
        return self.departure_time

    @property
    def delay(self) -> int | None:
        if self.arrival_delay is not None:
            return self.arrival_delay
        return self.departure_delay

    @property
    def scheduled_time(self) -> int | None:
        t, d = self.predicted_time, self.delay
        if t is None or d is None:
            return None
        return t - d


@dataclass(frozen=True, slots=True)
class TripSnapshot:
    """A trip's TripUpdate as it appeared in one feed snapshot."""

    trip_id: str
    start_date: str
    route_id: str
    direction_id: int | None
    stops: tuple[StopObs, ...]
    canceled: bool = False

    @property
    def key(self) -> TripKey:
        return (self.trip_id, self.start_date)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["stops"] = [asdict(s) for s in self.stops]
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TripSnapshot:
        return cls(
            trip_id=d["trip_id"],
            start_date=d["start_date"],
            route_id=d["route_id"],
            direction_id=d["direction_id"],
            stops=tuple(StopObs(**s) for s in d["stops"]),
            canceled=d.get("canceled", False),
        )


# --------------------------------------------------------------------------- events
# The event log carries exactly three event types. They are produced by the
# differ in ingest and consumed by the processor, the archiver and replay.

EventType = Literal["heartbeat", "trip_upserted", "trip_removed"]


@dataclass(frozen=True, slots=True)
class Event:
    type: EventType
    feed_ts: int
    trip: TripSnapshot | None = None  # trip_upserted
    trip_key: TripKey | None = None  # trip_removed / trip_upserted

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "feed_ts": self.feed_ts}
        if self.trip is not None:
            out["trip"] = self.trip.to_dict()
        if self.trip_key is not None:
            out["trip_key"] = list(self.trip_key)
        return out

    @classmethod
    def from_payload(cls, p: dict[str, Any]) -> Event:
        trip = TripSnapshot.from_dict(p["trip"]) if p.get("trip") else None
        key = tuple(p["trip_key"]) if p.get("trip_key") else None
        return cls(type=p["type"], feed_ts=int(p["feed_ts"]), trip=trip, trip_key=key)  # type: ignore[arg-type]

    @staticmethod
    def heartbeat(feed_ts: int) -> Event:
        return Event("heartbeat", feed_ts)

    @staticmethod
    def upserted(feed_ts: int, trip: TripSnapshot) -> Event:
        return Event("trip_upserted", feed_ts, trip=trip, trip_key=trip.key)

    @staticmethod
    def removed(feed_ts: int, key: TripKey) -> Event:
        return Event("trip_removed", feed_ts, trip_key=key)


# --------------------------------------------------------------------------- outputs

ArrivalMethod = Literal["dropped", "time", "removed"]


@dataclass(frozen=True, slots=True)
class Arrival:
    """An inferred actual arrival of a trip at a stop.

    `method` records which rule finalized it, so its quality can be audited:
    - dropped: the stop disappeared from the trip's update list (train passed it)
    - time:    feed time moved past the last prediction plus a grace period
    - removed: the whole trip left the feed after the prediction had passed
    """

    trip_id: str
    start_date: str
    route_id: str
    direction_id: int | None
    stop_id: str
    stop_sequence: int
    scheduled_ts: int | None
    actual_ts: int
    delay_s: int | None
    method: ArrivalMethod
    finalized_feed_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "arrival", **asdict(self)}


IncidentKind = Literal["bunching", "gap"]
IncidentAction = Literal["opened", "updated", "closed"]


@dataclass(frozen=True, slots=True)
class IncidentEvent:
    incident_id: str
    action: IncidentAction
    kind: IncidentKind
    route_id: str
    direction_id: int | None
    leader_trip: str
    follower_trip: str
    feed_ts: int
    stop_id: str | None
    ratio: float | None  # actual headway / scheduled headway at stop_id
    observations: int = 0
    stops: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        d = {"kind_": "incident", **asdict(self)}
        d["stops"] = list(self.stops)
        return d


Output = Arrival | IncidentEvent


def canonical_json(obj: Any) -> str:
    """Stable JSON used for hashing outputs in determinism tests."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))
