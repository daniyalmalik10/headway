"""The properties that make replay trustworthy.

1. Same events in, same outputs out (run twice, compare digests).
2. Crash anywhere, restore the checkpoint (through JSON, as stored in
   Postgres), continue: outputs identical to an uninterrupted run.
3. Duplicate or stale snapshots delivered to ingest change nothing.
"""

import json

from hypothesis import given, settings
from hypothesis import strategies as st

from headway.core import Pipeline, outputs_digest
from headway.differ import SnapshotDiffer
from headway.simulator import simulate

from .conftest import sim_events


def test_replay_twice_identical(one_day_events):
    a = outputs_digest(Pipeline().process_all(one_day_events))
    b = outputs_digest(Pipeline().process_all(one_day_events))
    assert a == b


@settings(max_examples=15, deadline=None)
@given(cuts=st.lists(st.floats(0.01, 0.99), min_size=1, max_size=4))
def test_checkpoint_restore_anywhere_gives_identical_outputs(one_day_events, cuts):
    events = one_day_events
    expected = outputs_digest(Pipeline().process_all(events))
    points = sorted({int(c * len(events)) for c in cuts})
    p, outputs, prev = Pipeline(), [], 0
    for cut in [*points, len(events)]:
        outputs += p.process_all(events[prev:cut])
        p = Pipeline.restore(json.loads(json.dumps(p.checkpoint())))  # simulated crash + restart
        prev = cut
    assert outputs_digest(outputs) == expected


def test_duplicate_and_stale_snapshots_change_nothing():
    from datetime import date

    snaps = list(simulate(date(2026, 12, 7), 1, 60))[300:500]
    clean = SnapshotDiffer()
    noisy = SnapshotDiffer()
    clean_events, noisy_events = [], []
    for i, (ts, trips) in enumerate(snaps):
        clean_events += clean.diff(ts, trips)
        noisy_events += noisy.diff(ts, trips)
        noisy_events += noisy.diff(ts, trips)  # CDN served the same copy again
        if i > 0:
            noisy_events += noisy.diff(snaps[i - 1][0], snaps[i - 1][1])  # an older copy
    assert noisy_events == clean_events
    assert outputs_digest(Pipeline().process_all(noisy_events)) == outputs_digest(
        Pipeline().process_all(clean_events)
    )


def test_ingest_restart_reemits_upserts_without_changing_outputs():
    events_full = sim_events(1, interval=60)
    expected = outputs_digest(Pipeline().process_all(events_full))
    # Ingest restarts at snapshot 400: its differ starts empty and re-sends every trip.
    from datetime import date

    snaps = list(simulate(date(2026, 12, 7), 1, 60))
    d1, d2 = SnapshotDiffer(), SnapshotDiffer()
    events = [e for ts, t in snaps[:400] for e in d1.diff(ts, t)]
    events += [e for ts, t in snaps[400:] for e in d2.diff(ts, t)]
    assert len(events) > len(events_full)
    assert outputs_digest(Pipeline().process_all(events)) == expected
