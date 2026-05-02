"""All Prometheus metrics in one place, so the SLO rules have one reference.

Label sets are tiny on purpose: Grafana Cloud Free allows 10k active series.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# ingest
FEED_FETCH = Counter("headway_feed_fetch_total", "Feed fetch attempts", ["outcome"])
FEED_BYTES = Histogram(
    "headway_feed_bytes", "Decompressed feed size", buckets=(1e5, 5e5, 1e6, 5e6, 1e7, 5e7)
)
FEED_HEADER_AGE = Gauge(
    "headway_feed_header_age_seconds", "Wall clock minus the newest feed header timestamp"
)
FEED_TRIPS = Gauge("headway_feed_rail_trips", "Rail trips in the latest snapshot")
FEED_ENTITIES = Gauge("headway_feed_entities", "All entities in the latest snapshot")
STALE_SNAPSHOTS = Counter("headway_feed_stale_snapshots_total", "Snapshots not newer than the last")
EVENTS_APPENDED = Counter("headway_events_appended_total", "Events written to the log", ["type"])

# processor / archiver
CONSUMER_LAG = Gauge(
    "headway_consumer_lag_events", "Head of log minus consumer offset", ["consumer"]
)
PIPELINE_FRESHNESS = Gauge(
    "headway_pipeline_freshness_seconds",
    "Wall clock minus the feed time of the newest event the processor has applied (SLO 1)",
)
ARRIVALS = Counter("headway_arrivals_total", "Inferred arrivals", ["method"])
INCIDENT_EVENTS = Counter(
    "headway_incident_events_total", "Incident lifecycle events", ["kind", "action"]
)
INCIDENTS_OPEN = Gauge("headway_incidents_open", "Currently open incidents")
ACTIVE_TRIPS = Gauge("headway_active_trips", "Trips held in the state engine")
LATE_EVENTS = Gauge(
    "headway_late_events_dropped", "Events dropped as late (cumulative, from state)"
)
BATCH_SECONDS = Histogram(
    "headway_batch_seconds", "Time to process and commit one batch", ["consumer"]
)
ARCHIVE_FILES = Counter("headway_archive_files_total", "Parquet files written")

# api
HTTP_REQUESTS = Counter("headway_http_requests_total", "API requests", ["route", "code_class"])
SSE_CLIENTS = Gauge("headway_sse_clients", "Connected SSE clients")
SSE_DROPPED = Counter("headway_sse_messages_dropped_total", "Messages dropped for slow SSE clients")
