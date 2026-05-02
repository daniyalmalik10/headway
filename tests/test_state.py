from headway.models import Event, StopObs, TripSnapshot
from headway.state import StateEngine

from .conftest import trip


def run(engine, *events):
    out = []
    for e in events:
        out.extend(engine.apply(e))
    return out


def test_stop_dropped_from_front_is_finalized_with_last_prediction():
    eng = StateEngine()
    out = run(
        eng,
        Event.upserted(100, trip("a", [(1, 160, 10), (2, 300, 10)])),
        Event.upserted(130, trip("a", [(1, 175, 25), (2, 315, 25)])),
        Event.upserted(190, trip("a", [(2, 320, 30)])),
    )
    (arr,) = out
    assert (arr.stop_sequence, arr.actual_ts, arr.delay_s, arr.method) == (1, 175, 25, "dropped")
    assert arr.scheduled_ts == 150


def test_time_rule_finalizes_stops_kept_in_feed_in_order():
    eng = StateEngine(grace_s=90)
    run(eng, Event.upserted(100, trip("a", [(1, 150, 0), (2, 250, 0), (3, 400, 0)])))
    assert run(eng, Event.heartbeat(230)) == []  # 150 + 90 > 230
    out = run(eng, Event.heartbeat(345))
    assert [(a.stop_sequence, a.method) for a in out] == [(1, "time"), (2, "time")]


def test_removed_trip_finalizes_only_passed_stops():
    eng = StateEngine(grace_s=90)
    run(eng, Event.upserted(100, trip("a", [(5, 180, 0), (6, 900, 0)])))
    out = run(eng, Event.removed(200, ("a", "20261207")))
    assert [(a.stop_sequence, a.method) for a in out] == [(5, "removed")]
    assert eng.trips == {}


def test_each_stop_finalized_once_even_if_it_reappears():
    eng = StateEngine()
    out = run(
        eng,
        Event.upserted(100, trip("a", [(1, 150, 0), (2, 250, 0)])),
        Event.upserted(200, trip("a", [(2, 260, 10)])),
        Event.upserted(210, trip("a", [(1, 151, 1), (2, 262, 12)])),  # glitch: stop 1 back
        Event.upserted(300, trip("a", [(3, 400, 0)])),
    )
    assert sorted(a.stop_sequence for a in out) == [1, 2]


def test_skipped_and_canceled():
    eng = StateEngine()
    skipped = TripSnapshot(
        "a", "d", "U8", 0, (StopObs(1, "s1", 150, 0, skipped=True), StopObs(2, "s2", 250, 0))
    )
    run(eng, Event.upserted(100, skipped))
    assert list(eng.trips[("a", "d")].pending) == [2]
    canceled = TripSnapshot("a", "d", "U8", 0, (), canceled=True)
    assert run(eng, Event.upserted(110, canceled)) == [] and eng.trips == {}


def test_late_events_and_stale_trip_updates_are_ignored():
    eng = StateEngine()
    run(eng, Event.upserted(200, trip("a", [(1, 500, 0)])), Event.heartbeat(300))
    assert run(eng, Event.upserted(250, trip("a", [(1, 999, 0)]))) == []
    assert eng.late_events == 1
    assert eng.trips[("a", "20261207")].pending[1].arrival_time == 500


def test_checkpoint_roundtrip_is_exact():
    eng = StateEngine()
    run(eng, Event.upserted(100, trip("a", [(1, 150, 5), (2, 250, 5)])), Event.heartbeat(260))
    clone = StateEngine.from_dict(eng.to_dict())
    assert clone.to_dict() == eng.to_dict()


def test_inference_accuracy_on_simulated_day(one_day_events):
    from datetime import date

    from headway.core import Pipeline
    from headway.models import Arrival
    from headway.simulator import ground_truth

    outs = [o for o in Pipeline().process_all(one_day_events) if isinstance(o, Arrival)]
    truth = ground_truth(date(2026, 12, 7), 1)
    assert len(outs) == len(truth)  # every stop of every trip inferred exactly once
    errors = [abs(a.actual_ts - truth[(a.trip_id, a.start_date, a.stop_sequence)]) for a in outs]
    assert sum(errors) / len(errors) < 10
