from headway.anomaly import HeadwayDetector, Thresholds
from headway.models import Arrival


def arr(trip, stop, actual, sched, ts=None):
    return Arrival(
        trip,
        "d",
        "U8",
        0,
        stop,
        int(stop[1:]),
        sched,
        actual,
        actual - sched,
        "dropped",
        ts or actual,
    )


def feed(det, arrivals):
    out = []
    for a in arrivals:
        out.extend(det.on_arrival(a))
    return out


def test_bunching_opens_after_two_stops_and_closes_on_recovery():
    det = HeadwayDetector()
    # Leader L runs late, follower F on time: headway shrinks from 300 s to 30 s.
    evs = feed(
        det,
        [
            arr("L", "s1", 1000, 1000),
            arr("F", "s1", 1300, 1300),  # ratio 1.0
            arr("L", "s2", 1450, 1120),
            arr("F", "s2", 1500, 1420),  # ratio 50/300
            arr("L", "s3", 1600, 1240),
            arr("F", "s3", 1630, 1540),  # ratio 30/300 -> open
            arr("L", "s4", 1700, 1360),
            arr("F", "s4", 1720, 1660),  # updated
            arr("L", "s5", 1800, 1480),
            arr("F", "s5", 1980, 1780),  # ratio 0.6 -> close
        ],
    )
    assert [(e.kind, e.action) for e in evs] == [
        ("bunching", "opened"),
        ("bunching", "updated"),
        ("bunching", "closed"),
    ]
    assert evs[1].observations == 2 and evs[1].stops == ("s3", "s4")
    assert evs[0].incident_id == evs[2].incident_id


def test_gap_needs_ratio_and_absolute_excess():
    det = HeadwayDetector()
    evs = feed(
        det,
        [
            arr("L", "s1", 1000, 1000),
            arr("F", "s1", 1800, 1300),  # 800/300, +500 s
            arr("L", "s2", 1120, 1120),
            arr("F", "s2", 1950, 1420),
        ],
    )
    assert [(e.kind, e.action) for e in evs] == [("gap", "opened")]


def test_infrequent_service_is_not_checked():
    det = HeadwayDetector(th=Thresholds(max_sched_s=1200))
    evs = feed(
        det,
        [
            arr("L", "s1", 1000, 1000),
            arr("F", "s1", 1010, 3000),
            arr("L", "s2", 1100, 1100),
            arr("F", "s2", 1110, 3100),
        ],
    )
    assert evs == []


def test_open_incident_closes_when_pair_goes_quiet():
    det = HeadwayDetector()
    feed(
        det,
        [
            arr("L", "s1", 1000, 1000),
            arr("F", "s1", 1030, 1300),
            arr("L", "s2", 1100, 1100),
            arr("F", "s2", 1130, 1400),
        ],
    )
    closed = det.on_clock(1130 + 901)
    assert [(e.kind, e.action) for e in closed] == [("bunching", "closed")]
    assert det.pairs == {}


def test_detector_checkpoint_roundtrip():
    det = HeadwayDetector()
    feed(det, [arr("L", "s1", 1000, 1000), arr("F", "s1", 1030, 1300)])
    assert HeadwayDetector.from_dict(det.to_dict()).to_dict() == det.to_dict()
