#!/usr/bin/env bash
# M6 (local): the NFR table. (1) a full sale with server-side p99s from /metrics; (2) overload
# the admission endpoints at 1-4x capacity and count status classes (NFR: overload is never 5xx).
set -uo pipefail
cd "$(dirname "$0")/.."
R=loadtest/results; PY=.venv/bin/python; UV=.venv/bin/uvicorn
docker compose up -d --wait >/dev/null 2>&1
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head >/dev/null 2>&1
export FLASHSALE_INVENTORY_SHARDS=16 FLASHSALE_TRUST_FORWARDED_FOR=true
export FLASHSALE_MOCK_LATENCY_MS=100 FLASHSALE_MOCK_JITTER_MS=100
MP=/tmp/claude-504/prom; pids=()
start() { local name=$1; shift; "$@" >"$R/m6-nfr-$name.log" 2>&1 & pids+=($!); }
startapi() { local name=$1 port=$2 mod=$3; rm -rf "$MP/$name"; mkdir -p "$MP/$name"
  PROMETHEUS_MULTIPROC_DIR="$MP/$name" start "$name" $UV "flashsale.entrypoints.$mod:app" --workers 4 --port "$port" --log-level warning --no-access-log; }
start gateway $UV flashsale.entrypoints.mock_gateway:app --port 8002 --log-level warning --no-access-log
startapi checkout 8000 checkout_api
startapi admission 8001 admission_api
start relay $PY -m flashsale.entrypoints.outbox_relay
start ticker $PY -m flashsale.entrypoints.admission_ticker
start sweeper $PY -m flashsale.entrypoints.sweeper
trap 'kill "${pids[@]}" 2>/dev/null; wait 2>/dev/null' EXIT
for port in 8000 8001 8002; do curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null "localhost:$port/docs"; done
envs() { python3 -c "import json,sys; d=json.loads(sys.argv[1]); print(f\"-e DROP_ID={d['drop_id']} -e MERCHANT_ID={d['merchant_id']} -e SECRET={d['secret']}\")" "$1"; }
k6() { local script=$1 tag=$2; shift 2
  docker run --rm -i --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG="$tag" "$@" \
    grafana/k6:2.4.0 run --quiet "/scripts/$script" 2>&1 | grep -v '^time=' | tail -1; }

echo "== 1. a full sale (2,000 buyers, 100 units)"
drop=$(uv run python loadtest/m3_setup.py 100 50 10 1 2 3)
docker run --rm -i --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG=m6-nfr-flow \
  -e BUYERS=2000 $(envs "$drop") grafana/k6:2.4.0 run --quiet /scripts/m4_flow.js 2>&1 | tee /tmp/claude-504/m6-nfr-k6.log \
  | grep -v '^time=' | tail -1
grep -oE 'error at [^"]{0,200}' /tmp/claude-504/m6-nfr-k6.log | sort | uniq -c > "$R/m6-nfr-flow-errors.txt" || true
d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
uv run python loadtest/m4_check.py "$d" | python3 -c "import json,sys; d=json.load(sys.stdin); print('audit', d['inventory']['oversold_by'], d['inventory']['problems'], 'reconcile', d['reconcile'], 'payments', d['payments'])"
echo "-- server-side latency, checkout-api"; uv run python loadtest/m6_p99.py http://localhost:8000/metrics /checkout /pay /details | tee "$R/m6-nfr-checkout-p99.json"
echo "-- server-side latency, admission-api"; uv run python loadtest/m6_p99.py http://localhost:8001/metrics | tee "$R/m6-nfr-admission-p99.json"

[ "${ONLY_FLOW:-0}" = 1 ] && exit 0
echo "== 2. overload"
drop=$(uv run python loadtest/m3_setup.py 1000 100 1); sleep 2
for rate in 5000 10000 20000; do k6 m3_endpoint.js "m6-nfr-serving-r$rate" $(envs "$drop") -e ENDPOINT=serving -e RATE=$rate; done
for rate in 2000 4000 8000; do k6 m3_endpoint.js "m6-nfr-join-r$rate" $(envs "$drop") -e ENDPOINT=join -e RATE=$rate; done
echo "tracebacks: $(grep -c Traceback $R/m6-nfr-*.log | paste -sd' ' -)"
