# ADR 0002: Functional core, feed time, and checkpoints for deterministic replay

**Status:** accepted · 2026-12-11

## Context
The project's central claims are that live results can be reproduced from the
archive, and that backtests use only information that existed at prediction time.
Both fail if logic reads the wall clock, iterates unordered collections, or holds
state that is not saved.

## Decision
1. All decision-making code (`differ`, `state`, `anomaly`, `core`, `ml/features`) is
   pure. It takes events, returns outputs, and does no I/O.
2. **Time is feed time**, the GTFS-RT header timestamp carried on every event. The
   wall clock is used only for metrics.
3. Every collection that drives output order is iterated in sorted order, and the
   outputs of each event are sorted.
4. The whole pipeline state serialises to JSON (`Pipeline.checkpoint()`) and is stored
   with the consumer offset, so a restart continues with exactly the state it had.
5. The archive stores the log's events unchanged (same `seq`), so replay feeds the
   core exactly what the processor saw.

## Consequences
- `headway replay --twice` re-runs any archived range and fails if the two digests differ. CI runs it.
- A property test cuts the stream at random points, round-trips the checkpoint
  through JSON, and asserts identical outputs (`tests/test_determinism.py`).
- Live, replay and ML dataset building share one code path, so there is no
  training/serving skew in features.
- Replaying a range that starts mid-day begins with empty state; the first ~2 h of a
  replay window are warm-up. Replays from service start (04:45) avoid this.
