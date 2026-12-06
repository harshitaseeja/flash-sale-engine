#!/usr/bin/env bash
# M4: the whole stack as real processes, then the full buyer journey (loadtest/m4_flow.js).
set -uo pipefail
cd "$(dirname "$0")/.."
R=loadtest/results
docker compose up -d --wait >/dev/null 2>&1
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head >/dev/null 2>&1
export FLASHSALE_INVENTORY_SHARDS=16 FLASHSALE_TRUST_FORWARDED_FOR=true FLASHSALE_MOCK_LATENCY_MS=100 FLASHSALE_MOCK_JITTER_MS=100
pids=()
start() { local name=$1; shift; "$@" >"$R/m4-$name.log" 2>&1 & pids+=($!); }
start gateway uv run uvicorn flashsale.entrypoints.mock_gateway:app --port 8002 --log-level warning --no-access-log
start checkout uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4 --port 8000 --log-level warning --no-access-log
start admission uv run uvicorn flashsale.entrypoints.admission_api:app --workers 4 --port 8001 --log-level warning --no-access-log
start relay uv run python -m flashsale.entrypoints.outbox_relay
start ticker uv run python -m flashsale.entrypoints.admission_ticker
start sweeper uv run python -m flashsale.entrypoints.sweeper
trap 'kill "${pids[@]}" 2>/dev/null; wait 2>/dev/null' EXIT
for port in 8000 8001 8002; do curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null "localhost:$port/docs"; done
drop=$(uv run python loadtest/m3_setup.py 100 50 10 1 2 3)
d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
envs=$(python3 -c "import json,sys; d=json.loads(sys.argv[1]); print(f\"-e DROP_ID={d['drop_id']} -e MERCHANT_ID={d['merchant_id']} -e SECRET={d['secret']}\")" "$drop")
started=$(date +%s)
docker run --rm -i --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG=m4-flow \
  -e BUYERS="${BUYERS:-2000}" -e DEBUG="${DEBUG:-0}" $envs grafana/k6:2.4.0 run --quiet /scripts/m4_flow.js 2>&1 | tee /tmp/claude-504/m4-k6.log | grep -v "^time=" | tail -1
echo "k6 took $(( $(date +%s) - started ))s; counter: $(curl -s localhost:8001/a/drops/$d/serving)"
uv run python loadtest/m4_check.py "$d" | tee "$R/m4-check.json"
grep -oE "error at [^\"]{0,220}" /tmp/claude-504/m4-k6.log | sort | uniq -c > "$R/m4-flow-errors.txt" || true
echo "k6 error reasons: $(wc -l < "$R/m4-flow-errors.txt") distinct (see $R/m4-flow-errors.txt)"
echo "errors in process logs: $(grep -ciE 'traceback' $R/m4-*.log | paste -sd' ' -)"
