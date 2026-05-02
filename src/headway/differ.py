"""Turn full feed snapshots into change events (change data capture).

VBB publishes the full dataset every time. Storing every snapshot would cost
gigabytes a day, so ingest keeps only what changed:

- heartbeat      once per new snapshot, so downstream feed time advances
- trip_upserted  a trip that is new or whose content changed
- trip_removed   a trip that was present last time and is now gone

Snapshots whose header timestamp is not newer than the last one are dropped
(VBB's CDN can serve a stale copy). If ingest restarts, the differ starts empty
and re-emits every trip as an upsert; downstream treats that as a no-op.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from headway.models import Event, TripKey, TripSnapshot, canonical_json


def trip_fingerprint(trip: TripSnapshot) -> str:
    return hashlib.blake2b(canonical_json(trip.to_dict()).encode(), digest_size=16).hexdigest()


@dataclass
class SnapshotDiffer:
    last_feed_ts: int | None = None
    fingerprints: dict[TripKey, str] = field(default_factory=dict)
    stale_snapshots: int = 0

    def diff(
        self, feed_ts: int, trips: tuple[TripSnapshot, ...] | list[TripSnapshot]
    ) -> list[Event]:
        if self.last_feed_ts is not None and feed_ts <= self.last_feed_ts:
            self.stale_snapshots += 1
            return []
        self.last_feed_ts = feed_ts
        events: list[Event] = [Event.heartbeat(feed_ts)]
        current: dict[TripKey, str] = {}
        for trip in sorted(trips, key=lambda t: t.key):
            fp = trip_fingerprint(trip)
            current[trip.key] = fp
            if self.fingerprints.get(trip.key) != fp:
                events.append(Event.upserted(feed_ts, trip))
        for key in sorted(self.fingerprints.keys() - current.keys()):
            events.append(Event.removed(feed_ts, key))
        self.fingerprints = current
        return events
