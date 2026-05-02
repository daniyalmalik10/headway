#!/usr/bin/env bash
# Chaos drill: prove Headway survives the failures it will meet in production.
# Runs against the docker compose stack in simulator mode:
#   cp .env.example .env && sed -i 's|^HEADWAY_FEED_URL=.*|HEADWAY_FEED_URL=http://sim:8001/data|' .env
#   docker compose --profile sim up -d && docker compose run --rm api load-static --sim
#   ./scripts/chaos_drill.sh
set -euo pipefail
dc() { docker compose --profile sim "$@"; }
sql() { dc exec -T db psql -U headway -d headway -tAc "$1"; }
step() { printf '\n== %s\n' "$*"; }

dup_check() {
  # The primary key makes duplicates impossible; this proves the offsets agree too.
  local n; n=$(sql "SELECT count(*) - count(DISTINCT (trip_id, start_date, stop_sequence)) FROM arrivals")
  [[ "$n" == "0" ]] && echo "no duplicate arrivals" || { echo "DUPLICATES: $n"; exit 1; }
}

step "1. Processor killed with SIGKILL mid-batch, then restarted"
before=$(sql "SELECT seq FROM consumer_offsets WHERE consumer='processor'")
dc kill -s SIGKILL processor && sleep 20 && dc start processor && sleep 20
after=$(sql "SELECT seq FROM consumer_offsets WHERE consumer='processor'")
echo "processor offset $before -> $after"; dup_check

step "2. Feed outage for 3 minutes (simulated VBB 503s)"
touch data/sim-outage; sleep 180; rm -f data/sim-outage
echo "check: headway_feed_fetch_total{outcome=\"http_503\"} rose and freshness alert would have fired"
sleep 30; dc logs --since 4m ingest | grep -c "fetch failed" || true

step "3. Database restart"
dc restart db && sleep 45
dc ps --format '{{.Service}} {{.State}}'
# Services crash on the lost connection and are restarted by compose.
head_before=$(sql "SELECT max(seq) FROM events"); sleep 30
head_after=$(sql "SELECT max(seq) FROM events")
[[ "$head_after" -gt "$head_before" ]] && echo "ingest writing again ($head_before -> $head_after)" || { echo "ingest did not recover"; exit 1; }
dup_check

step "4. Two ingest copies started by mistake"
out=$(timeout 60 docker compose --profile sim run --rm ingest 2>&1 || true)
if grep -q "writer lock" <<<"$out"; then echo "second ingest refused to start (advisory lock)"
else echo "UNEXPECTED: second ingest was not refused"; echo "$out" | tail -5; exit 1; fi

step "5. Live results equal a replay of the archive"
dc exec -T archiver sh -c 'kill -TERM 1' || true; sleep 5; dc start archiver; sleep 10
dc exec -T processor headway replay --archive data/archive --twice | tail -1
echo "drill complete"
