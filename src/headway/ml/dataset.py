"""Build a labelled dataset by replaying the archive through the pipeline.

At every `sample_every_s` of feed time we snapshot features for each active
trip and each stop 5 to 30 minutes ahead. When the pipeline later infers the
actual arrival at that stop, the waiting samples get their label. Samples whose
stop is never observed (trip vanished, data gap) are dropped and counted.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import pandas as pd

from headway.core import Pipeline
from headway.ml.features import Sample, samples_for_trip
from headway.models import Arrival, Event


@dataclass
class DatasetStats:
    events: int = 0
    samples_made: int = 0
    samples_labelled: int = 0


def build_dataset(
    events: Iterable[Event], sample_every_s: int = 60, grace_s: int | None = None
) -> tuple[pd.DataFrame, DatasetStats]:
    p = Pipeline.create(grace_s)
    stats = DatasetStats()
    waiting: dict[tuple[str, str, int], list[Sample]] = {}
    rows: list[dict] = []  # type: ignore[type-arg]
    next_sample = 0
    for e in events:
        stats.events += 1
        for o in p.process(e):
            if isinstance(o, Arrival) and o.delay_s is not None:
                for s in waiting.pop((o.trip_id, o.start_date, o.stop_sequence), []):
                    rows.append(
                        {
                            "trip_id": s.trip_id,
                            "start_date": s.start_date,
                            "stop_sequence": s.stop_sequence,
                            "made_feed_ts": s.made_feed_ts,
                            **s.features,
                            "actual_delay": o.delay_s,
                        }
                    )
                    stats.samples_labelled += 1
        now = p.engine.watermark
        if e.type == "heartbeat" and now >= next_sample:
            next_sample = now - now % sample_every_s + sample_every_s
            for key in sorted(p.engine.trips):
                for s in samples_for_trip(p, key, now):
                    waiting.setdefault(s.target_key, []).append(s)
                    stats.samples_made += 1
    return pd.DataFrame(rows), stats
