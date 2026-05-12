-- Headway schema. Idempotent: safe to run on every start.

-- The event log. Append-only, written by exactly one ingest process, so the
-- order of seq equals commit order (see docs/adr/0001-postgres-event-log.md).
CREATE TABLE IF NOT EXISTS events (
    seq         BIGSERIAL PRIMARY KEY,
    appended_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    feed_ts     BIGINT NOT NULL,
    type        TEXT NOT NULL,
    payload     JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS events_appended_at ON events (appended_at);

-- One row per consumer. `seq` and `checkpoint` are written in the same
-- transaction as the consumer's outputs, so a crash can never apply a batch
-- twice or lose one.
CREATE TABLE IF NOT EXISTS consumer_offsets (
    consumer   TEXT PRIMARY KEY,
    seq        BIGINT NOT NULL DEFAULT 0,
    checkpoint JSONB,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Static reference data (from the weekly VBB GTFS zip, or the simulator).
CREATE TABLE IF NOT EXISTS routes (
    route_id   TEXT PRIMARY KEY,
    short_name TEXT NOT NULL,
    route_type INT NOT NULL,
    color      TEXT
);
CREATE TABLE IF NOT EXISTS stops (
    stop_id TEXT PRIMARY KEY,
    name    TEXT NOT NULL,
    lat     DOUBLE PRECISION,
    lon     DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS route_patterns (
    route_id     TEXT NOT NULL,
    direction_id INT NOT NULL,
    stop_ids     TEXT[] NOT NULL,
    PRIMARY KEY (route_id, direction_id)
);
CREATE TABLE IF NOT EXISTS static_trips (
    trip_id      TEXT PRIMARY KEY,
    route_id     TEXT NOT NULL,
    direction_id INT
);
-- When each trip runs, for scripts/coverage.sql. Seconds count from the start of the
-- service day (noon minus 12 h) and exceed 86400 for trips after midnight, as in GTFS.
ALTER TABLE static_trips ADD COLUMN IF NOT EXISTS service_id TEXT;
ALTER TABLE static_trips ADD COLUMN IF NOT EXISTS first_departure_s INT;
ALTER TABLE static_trips ADD COLUMN IF NOT EXISTS last_arrival_s INT;
CREATE TABLE IF NOT EXISTS service_dates (
    service_id   TEXT NOT NULL,
    service_date DATE NOT NULL,
    PRIMARY KEY (service_id, service_date)
);

-- Derived data, written by the processor.
CREATE TABLE IF NOT EXISTS arrivals (
    trip_id           TEXT NOT NULL,
    start_date        TEXT NOT NULL,
    stop_sequence     INT NOT NULL,
    route_id          TEXT NOT NULL,
    direction_id      INT,
    stop_id           TEXT NOT NULL,
    scheduled_ts      BIGINT,
    actual_ts         BIGINT NOT NULL,
    delay_s           INT,
    method            TEXT NOT NULL,
    finalized_feed_ts BIGINT NOT NULL,
    PRIMARY KEY (trip_id, start_date, stop_sequence)
);
CREATE INDEX IF NOT EXISTS arrivals_route_time ON arrivals (route_id, direction_id, actual_ts);

CREATE TABLE IF NOT EXISTS trip_state (
    trip_id         TEXT NOT NULL,
    start_date      TEXT NOT NULL,
    route_id        TEXT NOT NULL,
    direction_id    INT,
    last_feed_ts    BIGINT NOT NULL,
    current_delay_s INT,
    last_stop_id    TEXT,
    last_stop_ts    BIGINT,
    upcoming        JSONB NOT NULL,
    PRIMARY KEY (trip_id, start_date)
);
CREATE INDEX IF NOT EXISTS trip_state_route ON trip_state (route_id, direction_id);

CREATE TABLE IF NOT EXISTS incidents (
    incident_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    route_id      TEXT NOT NULL,
    direction_id  INT,
    leader_trip   TEXT NOT NULL,
    follower_trip TEXT NOT NULL,
    opened_ts     BIGINT NOT NULL,
    last_ts       BIGINT NOT NULL,
    closed_ts     BIGINT,
    worst_ratio   DOUBLE PRECISION,
    observations  INT NOT NULL DEFAULT 0,
    stops         JSONB NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS incidents_open ON incidents (closed_ts) WHERE closed_ts IS NULL;

CREATE TABLE IF NOT EXISTS predictions (
    trip_id       TEXT NOT NULL,
    start_date    TEXT NOT NULL,
    stop_sequence INT NOT NULL,
    stop_id       TEXT NOT NULL,
    made_feed_ts  BIGINT NOT NULL,
    horizon_s     INT NOT NULL,
    vbb_delay_s   INT,
    p10_delay_s   INT NOT NULL,
    p50_delay_s   INT NOT NULL,
    p90_delay_s   INT NOT NULL,
    PRIMARY KEY (trip_id, start_date, stop_sequence)
);
