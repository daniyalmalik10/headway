# ADR 0004: Scope cuts and how the model is judged

**Status:** accepted · 2026-12-11

## Scope
v1 covers **U-Bahn and S-Bahn only**. Headway (bunching/gap) alerts only make sense
on frequent, fixed lines, and rail keeps the data volume small enough for one free VM.

| Cut or deferred | Reason |
| --- | --- |
| Kafka/Redpanda, TimescaleDB | ADR 0001; plain Postgres + Parquet cover the volume |
| Radar vehicle positions | HAFAS trip ids do not match GTFS trip ids; matching them is its own project |
| LLM features | Not needed; adds a paid or rate-limited dependency |
| MLflow, OpenTelemetry traces, Toxiproxy | One model, four services: a model directory + JSON scorecard, metrics + JSON logs, and a fault-injecting fake feed cover the need |
| SPA framework | One static HTML file draws the Marey chart |
| Terraform, k6, R2 offsite archive | Stretch goals once the core is proven |

## Model and evaluation
- **Model:** three LightGBM quantile regressors (p10/p50/p90) of the delay at a stop 5 to 30 min
  ahead. Gradient-boosted trees are strong on tabular data, train in seconds on 2 cores,
  and are explainable with feature importance. A deep sequence model would not be
  defensible with weeks of data.
- **Features:** current delay, VBB's own prediction, delay trend, stops ahead, horizon,
  time of day, weekday, and the headway to and delay of the train in front (bunching dynamics).
- **Opponents:** VBB's published prediction and a persistence baseline, scored on
  *identical* samples.
- **Leakage control:** features are computed inside a replay at the sampling moment, so
  they can only see what had been published then. Train and test are split by service date.
- **Reporting:** MAE per line and horizon bucket, skill vs VBB (1 − MAE_ours / MAE_vbb) and p10–p90 coverage
  (target 80%). Lines where we lose are published too.
- Under-coverage (about 75% on synthetic data) is expected from raw quantile regression;
  split-conformal calibration on a held-out day is the planned fix.
