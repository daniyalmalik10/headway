# Runbook

All services run under docker compose with `restart: unless-stopped` and are
designed to crash on unexpected errors and resume from their committed offset.
A restart is always safe.

Useful commands:
```bash
docker compose ps
docker compose logs --since 15m <service>
docker compose exec db psql -U headway -c "SELECT consumer, seq, now()-updated_at AS age FROM consumer_offsets"
docker compose exec db psql -U headway -c "SELECT max(seq) FROM events"
```

## Stale data
*Alert: HeadwayFreshnessBudgetBurnFast / Slow*
1. Check VBB first: <https://production.gtfsrt.vbb.de/news.atom.xml>. If an upstream
   outage is announced, note it in the incident log and wait. Nothing to fix on our side.
2. `headway_feed_fetch_total` by outcome: errors mean the fetch side (see next section);
   `ok` with a large `headway_feed_header_age_seconds` means VBB is serving an old snapshot.
3. If fetches are fine but freshness is bad, the processor is behind (see Consumer lag).

## Feed fetch failing
*Alert: HeadwayFeedFetchFailing*
- `http_429`: we exceeded 7 req/min. Check that only one ingest runs (the advisory
  lock should prevent two) and that `HEADWAY_POLL_INTERVAL_S` ≥ 8.6.
- `http_403`: likely blocked User-Agent. Make sure `HEADWAY_USER_AGENT` carries real contact details.
- Timeouts or connection errors: check the VM's network; the poller backs off up to 5 min by itself.
- `parse_error`: VBB changed the payload. Save a sample (`curl -H 'Accept-Encoding: gzip' …`) and open an issue.

## Consumer lag
*Alert: HeadwayConsumerLagging*
1. `docker compose logs processor`: a crash loop shows a repeating traceback at the same seq.
2. A "poison" event that crashes the pipeline: fix the code and redeploy. Never
   skip the offset by hand, since that would break determinism. The processor resumes
   where it stopped.
3. If it is just slow, check `headway_batch_seconds` and CPU on the VM (2 OCPU shared by everything).

## API errors
*Alert: HeadwayApiBudgetBurnFast*
1. `docker compose logs api` for tracebacks.
2. `/healthz` returns consumer offsets; a DB connectivity problem shows here first.
3. Restart the API: `docker compose restart api` (stateless).

## Disk filling up
- Postgres keeps 7 days of events (`HEADWAY_EVENT_RETENTION_DAYS`); the archiver prunes hourly.
- Parquet grows by roughly tens of MB per day for rail. Check with `du -sh data/archive`.

## Restoring from the archive
If Postgres is lost: start a fresh DB, `headway load-static`, then rebuild derived
tables by replaying (`headway replay --out` gives JSON lines of every arrival and
incident). The archive is the source of truth; Postgres is a cache of the last week.
