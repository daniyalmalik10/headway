"""Processor service: apply the pure pipeline to the log, exactly once.

Each loop reads a batch after the stored offset, runs it through the Pipeline,
and in ONE transaction writes arrivals, incidents, live trip state, optional
predictions, the new offset and a checkpoint of the pipeline state. If the
process dies anywhere, the transaction rolls back and the batch is re-run from
the previous checkpoint, giving the same outputs. The connection runs in
autocommit mode, so the only multi-statement transaction is the explicit one.
Primary keys on arrivals make writes idempotent as a second line of defence.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from psycopg.types.json import Jsonb

from headway import eventlog, metrics
from headway.config import Settings
from headway.core import Pipeline
from headway.models import Arrival, IncidentEvent, Output, TripKey

log = logging.getLogger("headway.processor")
CONSUMER = "processor"


class Processor:
    def __init__(self, conn: Any, settings: Settings, predictor: Any | None = None):
        self.conn = conn
        self.settings = settings
        self.predictor = predictor
        seq, ckpt = eventlog.load_offset(conn, CONSUMER)
        self.offset = seq
        self.pipeline = (
            Pipeline.restore(ckpt) if ckpt else Pipeline.create(settings.finalize_grace_s)
        )
        log.info("processor resuming at seq %d", seq)

    def step(self) -> int:
        """Process one batch. Returns the number of events handled."""
        t0 = time.perf_counter()
        records = eventlog.read_after(self.conn, self.offset, self.settings.processor_batch_size)
        if not records:
            return 0
        outputs: list[Output] = []
        for rec in records:
            outputs.extend(self.pipeline.process(rec.event))
        dirty = self.pipeline.take_dirty()
        new_offset = records[-1].seq
        with self.conn.transaction():
            self._write_outputs(outputs)
            self._write_trip_state(dirty)
            if self.predictor is not None:
                self._write_predictions(dirty)
            eventlog.save_offset(self.conn, CONSUMER, new_offset, self.pipeline.checkpoint())
        self.offset = new_offset
        self._observe(outputs, t0)
        return len(records)

    # ------------------------------------------------------------------ writes
    def _write_outputs(self, outputs: list[Output]) -> None:
        arrivals = [o for o in outputs if isinstance(o, Arrival)]
        incidents = [o for o in outputs if isinstance(o, IncidentEvent)]
        with self.conn.cursor() as cur:
            if arrivals:
                cur.executemany(
                    """INSERT INTO arrivals VALUES
                       (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    [
                        (
                            a.trip_id,
                            a.start_date,
                            a.stop_sequence,
                            a.route_id,
                            a.direction_id,
                            a.stop_id,
                            a.scheduled_ts,
                            a.actual_ts,
                            a.delay_s,
                            a.method,
                            a.finalized_feed_ts,
                        )
                        for a in arrivals
                    ],
                )
            for i in incidents:
                if i.action == "opened":
                    cur.execute(
                        """INSERT INTO incidents (incident_id, kind, route_id, direction_id,
                             leader_trip, follower_trip, opened_ts, last_ts, worst_ratio,
                             observations, stops)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (incident_id) DO NOTHING""",
                        (
                            i.incident_id,
                            i.kind,
                            i.route_id,
                            i.direction_id,
                            i.leader_trip,
                            i.follower_trip,
                            i.feed_ts,
                            i.feed_ts,
                            i.ratio,
                            i.observations,
                            Jsonb(list(i.stops)),
                        ),
                    )
                elif i.action == "updated":
                    cur.execute(
                        """UPDATE incidents SET last_ts=%s, observations=%s, stops=%s,
                             worst_ratio = CASE WHEN kind='bunching' THEN least(worst_ratio, %s)
                                                ELSE greatest(worst_ratio, %s) END
                           WHERE incident_id=%s""",
                        (
                            i.feed_ts,
                            i.observations,
                            Jsonb(list(i.stops)),
                            i.ratio,
                            i.ratio,
                            i.incident_id,
                        ),
                    )
                else:
                    cur.execute(
                        "UPDATE incidents SET closed_ts=%s, last_ts=%s WHERE incident_id=%s",
                        (i.feed_ts, i.feed_ts, i.incident_id),
                    )

    def _write_trip_state(self, dirty: set[TripKey]) -> None:
        trips = self.pipeline.engine.trips
        gone = [k for k in dirty if k not in trips]
        with self.conn.cursor() as cur:
            if gone:
                cur.executemany("DELETE FROM trip_state WHERE trip_id=%s AND start_date=%s", gone)
            rows = []
            for k in sorted(k for k in dirty if k in trips):
                st = trips[k]
                last = st.history[-1] if st.history else None
                upcoming = [
                    {"seq": seq, "stop_id": o.stop_id, "t": o.predicted_time, "delay": o.delay}
                    for seq, o in sorted(st.pending.items())
                ]
                rows.append(
                    (
                        k[0],
                        k[1],
                        st.route_id,
                        st.direction_id,
                        st.last_feed_ts,
                        st.current_delay,
                        last[1] if last else None,
                        last[2] if last else None,
                        Jsonb(upcoming),
                    )
                )
            if rows:
                cur.executemany(
                    """INSERT INTO trip_state VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (trip_id, start_date) DO UPDATE SET
                         last_feed_ts=EXCLUDED.last_feed_ts,
                         current_delay_s=EXCLUDED.current_delay_s,
                         last_stop_id=EXCLUDED.last_stop_id, last_stop_ts=EXCLUDED.last_stop_ts,
                         upcoming=EXCLUDED.upcoming""",
                    rows,
                )

    def _write_predictions(self, dirty: set[TripKey]) -> None:
        assert self.predictor is not None
        preds = self.predictor.predict_live(self.pipeline, dirty)
        if not preds:
            return
        with self.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO predictions VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (trip_id, start_date, stop_sequence) DO UPDATE SET
                     made_feed_ts=EXCLUDED.made_feed_ts, horizon_s=EXCLUDED.horizon_s,
                     vbb_delay_s=EXCLUDED.vbb_delay_s, p10_delay_s=EXCLUDED.p10_delay_s,
                     p50_delay_s=EXCLUDED.p50_delay_s, p90_delay_s=EXCLUDED.p90_delay_s""",
                preds,
            )

    # ----------------------------------------------------------------- metrics
    def _observe(self, outputs: list[Output], t0: float) -> None:
        for o in outputs:
            if isinstance(o, Arrival):
                metrics.ARRIVALS.labels(o.method).inc()
            else:
                metrics.INCIDENT_EVENTS.labels(o.kind, o.action).inc()
        eng = self.pipeline.engine
        metrics.PIPELINE_FRESHNESS.set(time.time() - eng.watermark if eng.watermark else 0)
        metrics.ACTIVE_TRIPS.set(len(eng.trips))
        metrics.LATE_EVENTS.set(eng.late_events)
        metrics.INCIDENTS_OPEN.set(
            sum(1 for p in self.pipeline.detector.pairs.values() if p.open_kind is not None)
        )
        metrics.BATCH_SECONDS.labels(CONSUMER).observe(time.perf_counter() - t0)


async def run(settings: Settings, conn: Any, stop: asyncio.Event | None = None) -> None:
    predictor = None
    if (settings.model_dir / "meta.json").exists():
        from headway.ml.model import DelayModel

        predictor = DelayModel.load(settings.model_dir)
        log.info("live predictions enabled (%s)", settings.model_dir)
    proc = Processor(conn, settings, predictor)
    stop = stop or asyncio.Event()
    while not stop.is_set():
        n = proc.step()
        lag = eventlog.head_seq(conn) - proc.offset
        metrics.CONSUMER_LAG.labels(CONSUMER).set(lag)
        if proc.pipeline.engine.watermark:
            metrics.PIPELINE_FRESHNESS.set(time.time() - proc.pipeline.engine.watermark)
        if n == 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1.0)
