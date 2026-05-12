-- Realtime coverage per route for one service day (default: today in Berlin).
--
--   docker compose exec -T db psql -U headway < scripts/coverage.sql
--
-- Needs VBB routes from `load-static`. Rows with route_id '= line' are line totals, because
-- VBB splits most S-Bahn lines into several route_ids.
--
--   scheduled   trips the static timetable has for the day
--   in_feed     of those, trips seen in the realtime feed at any point
--   feed_pct    in_feed / scheduled. Low early in the day for BVG: the U-Bahn operator
--               publishes trips only shortly before departure.
--   due         scheduled trips that ran while we were collecting
--   live        of those, trips that ever carried a delay, so VBB really tracked them
--   live_pct    live / due. Use THIS to judge a line: the feed also lists S-Bahn trips
--               that are only copied from the timetable, which makes feed_pct look perfect.
--   not_in_plan trips in the feed for this day that the timetable does not have
WITH params AS (
    SELECT (now() AT TIME ZONE 'Europe/Berlin')::date AS day  -- or e.g. DATE '2026-12-16'
),
bounds AS (
    -- GTFS times count from noon minus 12 h, which is also right on clock-change days.
    SELECT day,
           extract(epoch FROM (day + time '12:00') AT TIME ZONE 'Europe/Berlin')::bigint - 43200
               AS day_start,
           (SELECT min(feed_ts) FROM events) AS feed_from,
           (SELECT max(feed_ts) FROM events) AS feed_to
    FROM params
),
scheduled AS (
    SELECT t.trip_id, t.route_id,
           coalesce(b.day_start + t.first_departure_s <= b.feed_to
                    AND b.day_start + t.last_arrival_s >= b.feed_from, false) AS due
    FROM static_trips t
    JOIN service_dates s USING (service_id)
    JOIN bounds b ON s.service_date = b.day
),
feed AS (
    SELECT e.payload->'trip'->>'trip_id' AS trip_id,
           min(e.payload->'trip'->>'route_id') AS route_id,
           bool_or(jsonb_path_exists(
               e.payload, '$.trip.stops[*] ? (@.arrival_delay != null || @.departure_delay != null)'
           )) AS live
    FROM events e, params p
    WHERE e.type = 'trip_upserted'
      AND e.payload->'trip'->>'start_date' = to_char(p.day, 'YYYYMMDD')
    GROUP BY 1
),
trips AS (
    SELECT coalesce(s.route_id, f.route_id) AS route_id,
           s.trip_id IS NOT NULL AS planned,
           f.trip_id IS NOT NULL AS seen,
           coalesce(s.due, false) AS due,
           coalesce(f.live, false) AS live
    FROM scheduled s
    FULL JOIN feed f USING (trip_id)
),
counts AS (
    SELECT r.route_type, r.short_name, r.route_id, grouping(r.route_id) AS is_total,
           count(*) FILTER (WHERE planned) AS scheduled,
           count(*) FILTER (WHERE planned AND seen) AS in_feed,
           count(*) FILTER (WHERE due) AS due,
           count(*) FILTER (WHERE due AND live) AS live,
           count(*) FILTER (WHERE seen AND NOT planned) AS not_in_plan
    FROM routes r
    LEFT JOIN trips t USING (route_id)
    GROUP BY GROUPING SETS ((r.route_type, r.short_name, r.route_id), (r.route_type, r.short_name))
)
SELECT CASE route_type WHEN 400 THEN 'U-Bahn' WHEN 109 THEN 'S-Bahn' ELSE route_type::text END
           AS network,
       short_name AS line,
       CASE is_total WHEN 1 THEN '= line' ELSE route_id END AS route_id,
       scheduled, in_feed,
       round(100.0 * in_feed / nullif(scheduled, 0)) AS feed_pct,
       due, live,
       round(100.0 * live / nullif(due, 0)) AS live_pct,
       not_in_plan
FROM counts
ORDER BY network DESC, line, is_total DESC, route_id;
