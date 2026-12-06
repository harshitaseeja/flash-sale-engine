#!/usr/bin/env bash
# The reserve NFR in isolation: checkout-api + its dependencies only, no waiting-room storm.
set -uo pipefail
cd "$(dirname "$0")/.."
R=loadtest/results; UV=.venv/bin/uvicorn; PY=.venv/bin/python
docker compose up -d --wait >/dev/null 2>&1
export FLASHSALE_INVENTORY_SHARDS=16 FLASHSALE_TRUST_FORWARDED_FOR=true
MP=/tmp/claude-504/prom/iso; rm -rf "$MP"; mkdir -p "$MP"; pids=()
$UV flashsale.entrypoints.mock_gateway:app --port 8002 --log-level warning >/dev/null 2>&1 & pids+=($!)
PROMETHEUS_MULTIPROC_DIR="$MP" $UV flashsale.entrypoints.checkout_api:app --workers 4 --port 8000 --log-level warning --no-access-log >"$R/m6-reserve-checkout.log" 2>&1 & pids+=($!)
$UV flashsale.entrypoints.admission_api:app --workers 1 --port 8001 --log-level warning >/dev/null 2>&1 & pids+=($!)
$PY -m flashsale.entrypoints.outbox_relay >/dev/null 2>&1 & pids+=($!)
trap 'kill "${pids[@]}" 2>/dev/null; wait 2>/dev/null' EXIT
for port in 8000 8001; do curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null "localhost:$port/docs"; done
drop=$(uv run python loadtest/m3_setup.py 1000000 100 1)
d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
secret=$($PY -c "from flashsale.entrypoints.settings import Settings; print(Settings().platform_secret)")
for rate in ${RATES:-50 200 500}; do
  docker run --rm -i --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG="m6-reserve-r$rate" \
    -e DROP_ID="$d" -e PLATFORM_SECRET="$secret" -e RATE=$rate grafana/k6:2.4.0 run --quiet /scripts/m6_reserve.js 2>&1 | grep -v '^time=' | tail -1
done
echo "-- server-side:"; uv run python loadtest/m6_p99.py http://localhost:8000/metrics /checkout
