# Headway

**A real-time reliability monitor for Berlin's U-Bahn and S-Bahn.** Headway streams
VBB's official GTFS-Realtime feed, reconstructs when every train actually arrived,
detects bunching and gaps as they happen, and predicts delays 5 to 30 minutes ahead.
Its predictions are scored against VBB's own published predictions, on the same trips.

Every number it produces can be reproduced by replaying its Parquet archive, and it
runs on free infrastructure with written SLOs.

![Marey chart of a simulated U-Bahn line: each diagonal line is a train moving from station to station over an hour, solid for past arrivals and dashed for predictions](docs/img/marey.png)

*Each line is a train: solid is where it has been, dashed is where it is predicted to go.
Lines squeezing together mean bunching, wide bands mean gaps. Simulator data, not real trains.*

## Scorecard

> **These numbers are from the built-in simulator, not real VBB data.** VBB publishes
> no historical archive, so the real scorecard needs 3 to 4 weeks of Headway's own
> archive first. Real-world skill will be lower; the method is what this table shows.

Backtest: 14 simulated days, trained on the first 10 and tested on the last 4, about
116k predictions. MAE in seconds of the predicted delay at the target stop.

| Horizon | Headway p50 | VBB-style prediction | Persistence | Skill vs VBB | p10–p90 coverage |
| --- | ---: | ---: | ---: | ---: | ---: |
| 5–10 min | 22.4 | 34.2 | 44.3 | 35% | 78% |
| 10–20 min | 37.2 | 56.4 | 66.4 | 34% | 77% |
| 20–30 min | 58.5 | 78.6 | 89.2 | 26% | 76% |

The gain is largest on the frequent line (sim-u1, 30–40%) and small on the 10-minute
line (sim-s1, 9–16%), because the model learns bunching dynamics from the headway to
the train in front. The bands under-cover (target 80%); conformal calibration is the
planned fix. Reproduce it with:
`headway simulate --days 14 --start 2026-05-02 && headway backtest --archive data/sim-archive`.

## Architecture

```mermaid
flowchart LR
  VBB[VBB GTFS-RT<br/>7 req/min, no key] -->|poll 10 s, ETag, backoff| ING[ingest<br/>parse + rail filter<br/>snapshot diff]
  ING -->|append| LOG[(Postgres<br/>events log)]
  LOG --> PROC[processor<br/>state engine<br/>headway detector<br/>predictions]
  LOG --> ARC[archiver]
  PROC -->|outputs + offset + checkpoint<br/>in one transaction| DB[(Postgres<br/>arrivals, trip_state,<br/>incidents, predictions)]
  ARC --> PQ[(Parquet archive<br/>hourly partitions)]
  PQ --> REPLAY[replay / backtest<br/>same pure core]
  REPLAY --> MODEL[LightGBM p10/p50/p90<br/>+ scorecard.json]
  MODEL -.-> PROC
  DB --> API[FastAPI<br/>REST + SSE + /metrics]
  API --> WEB[Marey chart<br/>Cloudflare Pages]
  API & PROC & ING -.->|metrics| GRAF[Grafana Cloud Free<br/>SLO burn-rate alerts]
```

The design is a **functional core with an imperative shell**. Everything that decides
anything (the snapshot differ, state engine, headway detector and feature builder) is
pure, uses feed time instead of the wall clock, and checkpoints to JSON. The services
around it only move data. That one choice is what makes replay deterministic,
restarts exact, and backtests leak-free.

## The hard parts, and the decisions behind them

| Problem | Decision | Where |
| --- | --- | --- |
| GTFS-RT gives predictions, never actual arrivals | Finalise each stop once with its last prediction when it drops out of the feed, or 90 s after it is due. Inference error on the simulator: 7.7 s mean | [ADR 0003](docs/adr/0003-inferring-arrivals.md), `state.py` |
| Restarts must not lose or double-count anything | Postgres as the event log; outputs, offset and state checkpoint commit in one transaction. A test injects 5 crashes and checks the result matches an uninterrupted run | [ADR 0001](docs/adr/0001-postgres-event-log.md), `services/processor.py` |
| Replays and backtests must match live | Pure core, feed time, sorted iteration, archive keeps log `seq`. `headway replay --twice` fails on any difference; a property test restores checkpoints at random points | [ADR 0002](docs/adr/0002-functional-core-deterministic-replay.md), `tests/test_determinism.py` |
| VBB allows 7 requests a minute and blocks default user agents | Rate limiter in code, conditional GET, exponential backoff with full jitter, Retry-After, required contact User-Agent | `poller.py` |
| Full snapshots would cost GBs a day | Ingest stores changes only (trip upserted / removed + heartbeat); stale or duplicate snapshots are dropped | `differ.py` |
| Alerts must not flap | Bunching/gap incidents open after 2 bad stops for the same pair of trains and close with hysteresis | `anomaly.py` |
| An honest model evaluation | Same features online and offline, computed inside a replay; time split by service date; scored against VBB on identical samples | [ADR 0004](docs/adr/0004-scope-and-evaluation.md), `ml/` |
| Slow browser clients | One DB poller fans out to per-client bounded queues; slow clients drop their oldest messages, counted in a metric | `api/app.py` |

What was deliberately left out (Kafka, TimescaleDB, LLMs, buses and trams, vehicle
positions) and why is in [ADR 0004](docs/adr/0004-scope-and-evaluation.md).

## Deploy it

The default deployment is a static site on Cloudflare Pages that replays a recorded
period, so it needs no server. Record with the live setup below, then:

```bash
docker compose exec processor headway export-demo --date YYYY-MM-DD --start 07:00 --end 10:00 --out data/demo
./scripts/deploy_pages.sh data/demo
```

With no API to talk to, the page loads those files, says which day they were recorded,
and **Replay 60×** plays them. A live server is optional: `deploy/oci/`
creates and sets up a free Oracle Cloud VM by itself. Both are described in [docs/deploy.md](docs/deploy.md).

## Run it

**With the simulator** (no network needed, good for a first look):

```bash
cp .env.example .env
sed -i 's|^HEADWAY_FEED_URL=.*|HEADWAY_FEED_URL=http://sim:8001/data|' .env
docker compose --profile sim up -d --build
docker compose run --rm api load-static --sim
open http://localhost:8000
```

**With live VBB data:** set a real `HEADWAY_USER_AGENT` with your contact details in
`.env` (VBB's terms), then:

```bash
docker compose up -d --build
docker compose run --rm api load-static     # downloads VBB static GTFS, keeps rail only
```

**Without Docker** (Python 3.12+, a local Postgres):

```bash
pip install -e ".[dev]"
export HEADWAY_DATABASE_URL=postgresql://headway:headway@localhost:5432/headway
headway load-static --sim
headway sim-server &                        # or point HEADWAY_FEED_URL at VBB
HEADWAY_FEED_URL=http://localhost:8001/data headway ingest &
HEADWAY_METRICS_PORT=9101 headway processor &
HEADWAY_METRICS_PORT=9102 headway archiver &
headway api
```

Deployment on Oracle Always Free, Cloudflare Pages and Grafana Cloud Free:
[docs/deploy.md](docs/deploy.md).

## Operating it

- **SLOs:** 99% of minutes with train data under 90 s old; 99.5% API availability.
  Burn-rate alert rules as code. See [docs/slo.md](docs/slo.md) and [`ops/alerts/`](ops/alerts/slo-rules.yml).
- **Runbook:** [docs/runbook.md](docs/runbook.md). **Postmortems:** [template](docs/postmortem-template.md).
- **Chaos drill:** [`scripts/chaos_drill.sh`](scripts/chaos_drill.sh) kills the processor
  mid-batch, simulates a 3-minute VBB outage, restarts the database, starts a second
  ingest, and checks there are no duplicate arrivals and that live output equals a replay.
  Its first run found a real bug: after a database restart, ingest kept retrying on a
  dead connection and silently lost its writer lock. Ingest now exits on database
  errors and lets Docker restart it.

## Tests

```bash
pytest -q                                   # 33 unit and property tests
HEADWAY_TEST_DATABASE_URL=postgresql://... pytest -q   # + 4 Postgres integration tests
headway simulate --days 3 --out /tmp/arc && headway replay --archive /tmp/arc --twice
```

CI runs lint (ruff), types (mypy), all tests against Postgres 16, the replay
determinism check and a Docker build.

## Layout

```
src/headway/
  models.py         events and outputs (plain immutable data)
  gtfsrt.py         protobuf <-> TripSnapshot, rail filter
  differ.py         full snapshots -> change events
  state.py          predictions -> inferred arrivals          (pure)
  anomaly.py        arrivals -> bunching/gap incidents        (pure)
  core.py           the pipeline, checkpoints, output digest  (pure)
  eventlog.py       Postgres log, offsets, retention
  archive.py        Parquet archive, de-duplicating reader
  poller.py         rate limiter, backoff, conditional GET
  services/         ingest, processor, archiver
  ml/               features, dataset builder, model + backtest
  api/              FastAPI app and the static Marey page
  simulator.py      synthetic lines with real bunching dynamics
  simserver.py      fake VBB endpoint with fault injection
```

## Data and licence

Realtime and schedule data © VBB Verkehrsverbund Berlin-Brandenburg GmbH, licensed
under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Headway is not
affiliated with VBB, BVG or S-Bahn Berlin. Code under the MIT licence.

Known upstream issue: VBB reports that the realtime feed has lacked some data since
4 June 2026. Headway reports coverage per snapshot (`headway_feed_rail_trips`) and
records how each arrival was inferred, so gaps are visible rather than hidden.
