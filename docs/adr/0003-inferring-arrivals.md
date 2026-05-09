# ADR 0003: Inferring actual arrivals from a predictions-only feed

**Status:** accepted · 2026-05-02

## Context
VBB's GTFS-RT feed publishes TripUpdates (predicted arrival per stop) and no vehicle
positions. Every downstream number (headways, incidents, the model's labels and
the scorecard) needs *actual* arrival times, which the feed never states.

## Decision
A stop is finalised once, with the **last prediction seen for it**, by the first of
these rules to fire:

| Rule | Fires when | Why it is reasonable |
| --- | --- | --- |
| `dropped` | the stop disappears from the front of the trip's update list | agencies drop passed stops; the last prediction was made seconds before |
| `time` | feed time > last prediction + 90 s and the stop is still listed | some feeds keep passed stops; 90 s covers normal dwell and update lag |
| `removed` | the trip leaves the feed and the prediction has already passed | end of trip |

Stops after the furthest due stop are finalised in order (a train cannot skip a
stop). `SKIPPED` stops and `CANCELED` trips produce no arrivals. Each arrival records
which rule produced it, so the data quality is auditable per rule.

## Consequences
- On the simulator, where the truth is known, all 2,880 stop visits in a day are
  inferred, with a mean absolute error of 7.7 s (bounded by the simulator's ±15 s
  near-platform noise). This is a test in `tests/test_state.py`.
- Known failure: if VBB stops updating a delayed train, the `time` rule finalises it
  too early. The radar endpoint (vehicle positions) would catch this, and is the
  first deferred item.
- Since 2026-06-04 VBB reports missing data for some trips. The method breakdown
  and `headway_feed_rail_trips` show coverage per day; demo lines are chosen from
  lines with complete data.
