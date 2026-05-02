# Service level objectives

Two SLOs, chosen because they are what a rider-facing user of Headway would notice.
Rules live in [`ops/alerts/slo-rules.yml`](../ops/alerts/slo-rules.yml).

| SLO | SLI (how it is measured) | Objective | Error budget (30 days) |
| --- | --- | --- | --- |
| **Freshness** | share of minutes where `headway_pipeline_freshness_seconds` (wall clock minus the feed time of the newest event the processor applied) is under 90 s | 99% | ~7.2 hours stale |
| **API availability** | share of requests to the API that are not 5xx (`headway_http_requests_total`) | 99.5% | ~3.6 hours of errors at constant traffic |

**Why 90 s:** VBB is polled every 10 s, and its own snapshots are typically under
30 s old. 90 s allows a few failed polls plus processing without paging anyone.

**Why not 99.9%:** the upstream feed is a free public service with documented
outages in 2026. An SLO tighter than the dependency is a promise we cannot keep.
When VBB's news feed confirms an upstream outage, the burned budget is noted in the
postmortem but is not "our" failure.

**Alerting:** multi-window, multi-burn-rate alerts. A page fires when the 1 h burn
rate exceeds 14.4× (2% of the monthly budget in an hour), confirmed by the 5 min window.
A ticket fires at 6× over 6 h.

**Tracked, not paged:** prediction quality. The weekly scorecard (MAE vs VBB,
interval coverage) is reviewed manually; a model regression is a ticket, never a page.
