#!/usr/bin/env bash
# M3 experiment: run the whole stack as real processes, then
#   E1 flow:    BUYERS buyers for a 100-unit drop, full journey (join → poll → admit → hold → buy)
#   E2 serving: the cacheable counter at fixed arrival rates
#   E3 join:    new buyers joining at fixed arrival rates
# Results: loadtest/results/m3-*.json, process logs in loadtest/results/m3-*.log
set -uo pipefail
cd "$(dirname "$0")/.."
R=loadtest/results
docker compose up -d --wait >/dev/null 2>&1
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head >/dev/null 2>&1
export FLASHSALE_INVENTORY_SHARDS=16 FLASHSALE_TRUST_FORWARDED_FOR=true
pids=()
start() { local name=$1; shift; "$@" >"$R/m3-$name.log" 2>&1 & pids+=($!); }
start checkout uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4 --port 8000 --log-level warning --no-access-log
start admission uv run uvicorn flashsale.entrypoints.admission_api:app --workers 4 --port 8001 --log-level warning --no-access-log
start relay uv run python -m flashsale.entrypoints.outbox_relay
start ticker uv run python -m flashsale.entrypoints.admission_ticker
start sweeper uv run python -m flashsale.entrypoints.sweeper
trap 'kill "${pids[@]}" 2>/dev/null; wait 2>/dev/null' EXIT
for port in 8000 8001; do curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null "localhost:$port/docs"; done

k6() {  # $1=script $2=tag, then -e pairs
  local script=$1 tag=$2; shift 2
  docker run --rm -i --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" \
    -e TAG="$tag" "$@" grafana/k6:2.4.0 run --quiet "/scripts/$script" 2>&1 | grep -v '^time=' | tail -1
}
env_for() { python3 -c "import json,sys; d=json.loads(sys.argv[1]); print(f\"-e DROP_ID={d['drop_id']} -e MERCHANT_ID={d['merchant_id']} -e SECRET={d['secret']}\")" "$1"; }

echo "== E1 flow"
for buyers in 2000; do
  drop=$(uv run python loadtest/m3_setup.py 100 50 8)
  k6 m3_flow.js "m3-flow-b$buyers" $(env_for "$drop") -e BUYERS=$buyers
  d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
  echo "audit: $(curl -s localhost:8000/drops/$d/stock/audit)" | tee "$R/m3-flow-b$buyers.audit.json"
  echo "counter: $(curl -s localhost:8001/a/drops/$d/serving)"
done

[ "${ONLY_E1:-0}" = 1 ] && exit 0
echo "== E2 serving"
drop=$(uv run python loadtest/m3_setup.py 1000 100 1); sleep 2
for rate in 2000 5000 10000; do k6 m3_endpoint.js "m3-serving-r$rate" $(env_for "$drop") -e ENDPOINT=serving -e RATE=$rate; done
echo "== E3 join"
for rate in 1000 2000 4000; do k6 m3_endpoint.js "m3-join-r$rate" $(env_for "$drop") -e ENDPOINT=join -e RATE=$rate; done
echo "errors in process logs: $(grep -ciE 'traceback|error' $R/m3-*.log | paste -sd' ' -)"
