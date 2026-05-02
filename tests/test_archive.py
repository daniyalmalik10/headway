from headway import archive
from headway.core import Pipeline, outputs_digest


def test_archive_roundtrip_and_replay_matches_live(tmp_path, one_day_events):
    archive.write_events(tmp_path, one_day_events, chunk=5000)
    back = [e for _s, e in archive.read_events(tmp_path)]
    assert back == one_day_events
    assert outputs_digest(Pipeline().process_all(back)) == outputs_digest(
        Pipeline().process_all(one_day_events)
    )


def test_overlapping_parts_are_deduplicated(tmp_path, one_day_events):
    rows = [
        (i + 1, e.feed_ts, e.type, __import__("json").dumps(e.to_payload()))
        for i, e in enumerate(one_day_events[:300])
    ]
    archive.write_rows(tmp_path, rows[:200])
    archive.write_rows(tmp_path, rows[150:])  # archiver crashed and re-wrote 150..200
    seqs = [s for s, _ in archive.read_events(tmp_path)]
    assert seqs == list(range(1, 301))


def test_time_range_filter(tmp_path, one_day_events):
    archive.write_events(tmp_path, one_day_events)
    mid = one_day_events[len(one_day_events) // 2].feed_ts
    got = [e for _s, e in archive.read_events(tmp_path, start_ts=mid)]
    assert got and all(e.feed_ts >= mid for e in got)
