#!/usr/bin/env bash
# M6 (local): the full M4 journey while a chaos timeline kills and restarts real processes and
# disrupts Postgres and Redis. Afterwards: inventory audit, reconciliation, money vs orders.
set -uo pipefail
cd "$(dirname "$0")/.."
R=loadtest/results; PY=.venv/bin/python; UV=.venv/bin/uvicorn
docker compose up -d --wait >/dev/null 2>&1
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head >/dev/null 2>&1
export FLASHSALE_INVENTORY_SHARDS=16 FLASHSALE_TRUST_FORWARDED_FOR=true FLASHSALE_MOCK_LATENCY_MS=100 FLASHSALE_MOCK_JITTER_MS=100
TL=$R/m6-faults-timeline.txt; : > "$TL"
note() { echo "$(date +%s) $*" | tee -a "$TL"; }
# macOS ships bash 3.2 (no associative arrays): one PID file per process role.
P=/tmp/claude-504/m6-pids; rm -rf "$P"; mkdir -p "$P"
start() { local name=$1; shift; "$@" >>"$R/m6-$name.log" 2>&1 & echo $! > "$P/$name"; note "started $name pid $(cat "$P/$name")"; }
kill9() { kill -9 "$(cat "$P/$1")" 2>/dev/null && note "KILL -9 $1"; }
start gateway $UV flashsale.entrypoints.mock_gateway:app --port 8002 --log-level warning --no-access-log
start checkout $UV flashsale.entrypoints.checkout_api:app --workers 4 --port 8000 --log-level warning --no-access-log
start admission $UV flashsale.entrypoints.admission_api:app --workers 4 --port 8001 --log-level warning --no-access-log
start relay $PY -m flashsale.entrypoints.outbox_relay
start tickerA $PY -m flashsale.entrypoints.admission_ticker
start tickerB $PY -c "import asyncio; from flashsale.entrypoints import admission_ticker as t; from flashsale.entrypoints.settings import Settings; t.setup_logging('admission-ticker-b'); asyncio.run(t.main(Settings(), metrics_port=9117))"
start sweeper $PY -m flashsale.entrypoints.sweeper
trap 'for f in "$P"/*; do kill "$(cat "$f")" 2>/dev/null; done; docker compose unpause redis >/dev/null 2>&1; wait 2>/dev/null' EXIT
for port in 8000 8001 8002; do curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null "localhost:$port/docs"; done
drop=$(uv run python loadtest/m3_setup.py 100 50 10 1 2 3)
d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
envs=$(python3 -c "import json,sys; d=json.loads(sys.argv[1]); print(f\"-e DROP_ID={d['drop_id']} -e MERCHANT_ID={d['merchant_id']} -e SECRET={d['secret']}\")" "$drop")
note "drop $d (T0 in 10 s)"

chaos() {
  sleep 20; kill9 sweeper
  sleep 5;  kill9 tickerA
  sleep 10; kill9 relay
  sleep 5;  start sweeper $PY -m flashsale.entrypoints.sweeper
  sleep 5;  start tickerA $PY -m flashsale.entrypoints.admission_ticker
  sleep 5;  start relay $PY -m flashsale.entrypoints.outbox_relay
  sleep 10; kill9 tickerB
  sleep 10; note "postgres RESTART"; docker compose restart postgres >/dev/null 2>&1; note "postgres back"
  sleep 30; note "redis PAUSE 5s"; docker compose pause redis >/dev/null 2>&1; sleep 5
  docker compose unpause redis >/dev/null 2>&1; note "redis UNPAUSED"
}
chaos & CHAOS=$!
docker run --rm -i --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG=m6-faults \
  -e BUYERS="${BUYERS:-2000}" $envs grafana/k6:2.4.0 run --quiet /scripts/m4_flow.js 2>&1 \
  | tee /tmp/claude-504/m6-k6.log | grep -v "^time=" | tail -1
wait $CHAOS 2>/dev/null
note "k6 done; letting the sweeper settle for 20 s"; sleep 20
echo "counter: $(curl -s localhost:8001/a/drops/$d/serving)"
uv run python loadtest/m4_check.py "$d" | tee "$R/m6-faults-check.json"
grep -oE 'error at [^"]{0,160}' /tmp/claude-504/m6-k6.log | sed -E 's/[0-9a-f-]{36}//g' | sort | uniq -c | sort -rn > "$R/m6-faults-errors.txt"
echo "k6 error reasons:"; head -8 "$R/m6-faults-errors.txt"
echo "tracebacks per process log: $(grep -c Traceback $R/m6-*.log | paste -sd' ' -)"
