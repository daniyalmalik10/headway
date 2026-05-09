# ADR 0001: Postgres is the event log (not Kafka/Redpanda)

**Status:** accepted · 2026-05-02

## Context
Headway needs an ordered, durable log between ingest and its consumers, so that
consumers can restart safely and the history can be replayed. The design draft
used Redpanda (Kafka API). The workload is one producer writing one snapshot every
10 s: a heartbeat plus the trips that changed, on the order of 10 to 100 events per poll
for U-Bahn and S-Bahn. The box is an Oracle Always Free A1 VM with 2 OCPU and 12 GB.

## Decision
Use an append-only `events` table in Postgres with a `BIGSERIAL` sequence as the
offset, and a `consumer_offsets` table. A consumer writes its outputs, its new
offset and a checkpoint of its in-memory state **in one transaction**.

## Consequences
- **Exactly-once effects for free.** Output and offset commit atomically, so a crash
  replays the batch from the last checkpoint and produces identical rows. With Kafka
  this needs idempotent producers plus transactional writes to an external DB, or
  the outbox pattern; here it is one `BEGIN … COMMIT`. Covered by
  `tests/test_db.py::test_processor_is_exactly_once_across_crashes`.
- One fewer service to run, monitor and upgrade; about 1 GB of RAM saved.
- **Ordering caveat:** sequence values are assigned before commit, so with
  concurrent writers a reader could skip a late-committing row. We have exactly one
  writer, enforced by `pg_try_advisory_lock` at ingest start-up.
- Postgres keeps only the last 7 days of events. The Parquet archive is the long-term log.
- Fan-out is by polling (`seq > offset`), adding up to 1 s of latency. Fine for a 10 s feed.

## When to revisit
Switch to Kafka/Redpanda if any of these become true: several independent
producers (more cities or feeds), more than ~1k events/s, consumers owned by other
teams that need their own retention and replay, or the need for stream joins
across topics. The `eventlog` module is the only code that would change.
