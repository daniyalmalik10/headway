"""The pure processing core: events in, outputs out.

The processor service, the replay CLI and the ML dataset builder all drive this
same object, which is why live results, replays and backtests agree.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from headway.anomaly import HeadwayDetector, Thresholds
from headway.models import Arrival, Event, IncidentEvent, Output, TripKey, canonical_json
from headway.state import StateEngine

CHECKPOINT_VERSION = 1


@dataclass
class Pipeline:
    engine: StateEngine = field(default_factory=StateEngine)
    detector: HeadwayDetector = field(default_factory=HeadwayDetector)
    dirty_trips: set[TripKey] = field(default_factory=set)
    events_seen: int = 0

    @classmethod
    def create(cls, grace_s: int | None = None, thresholds: Thresholds | None = None) -> Pipeline:
        eng = StateEngine() if grace_s is None else StateEngine(grace_s=grace_s)
        det = HeadwayDetector() if thresholds is None else HeadwayDetector(th=thresholds)
        return cls(engine=eng, detector=det)

    def process(self, event: Event) -> list[Output]:
        self.events_seen += 1
        before = self.engine.watermark
        if event.trip_key is not None:
            self.dirty_trips.add(event.trip_key)
        arrivals = self.engine.apply(event)
        out: list[Output] = []
        for a in arrivals:
            self.dirty_trips.add((a.trip_id, a.start_date))
            out.append(a)
            out.extend(self.detector.on_arrival(a))
        if self.engine.watermark > before:
            out.extend(self.detector.on_clock(self.engine.watermark))
        return out

    def process_all(self, events: Iterable[Event]) -> list[Output]:
        out: list[Output] = []
        for e in events:
            out.extend(self.process(e))
        return out

    def take_dirty(self) -> set[TripKey]:
        d, self.dirty_trips = self.dirty_trips, set()
        return d

    # -------------------------------------------------------------- checkpoint
    def checkpoint(self) -> dict[str, Any]:
        return {
            "v": CHECKPOINT_VERSION,
            "events_seen": self.events_seen,
            "engine": self.engine.to_dict(),
            "detector": self.detector.to_dict(),
        }

    @classmethod
    def restore(cls, d: dict[str, Any]) -> Pipeline:
        if d.get("v") != CHECKPOINT_VERSION:
            raise ValueError(f"unsupported checkpoint version {d.get('v')}")
        p = cls(
            engine=StateEngine.from_dict(d["engine"]),
            detector=HeadwayDetector.from_dict(d["detector"]),
        )
        p.events_seen = d["events_seen"]
        return p


def output_to_dict(o: Output) -> dict[str, Any]:
    return o.to_dict()


def outputs_digest(outputs: Iterable[Output]) -> str:
    """Order-sensitive hash of outputs: equal digests mean identical results."""
    h = hashlib.sha256()
    for o in outputs:
        h.update(canonical_json(o.to_dict()).encode())
        h.update(b"\n")
    return h.hexdigest()


__all__ = ["Arrival", "IncidentEvent", "Pipeline", "outputs_digest"]
