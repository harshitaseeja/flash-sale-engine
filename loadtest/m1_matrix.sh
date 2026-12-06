#!/usr/bin/env bash
# M1 matrix: for each adapter, restart the API with it, then run
#   correctness: STOCK=100 at 250/1000/2000 req/s, 3 runs each
#   ceiling:     STOCK=10,000,000 (never sells out, every request writes the hot row)
#                at 500/1000/2000/3000 req/s, 2 runs each
# Needs `docker compose up -d` and migrations applied. Results: loadtest/results/m1-*.json
set -uo pipefail
cd "$(dirname "$0")/.."
ADAPTERS=${ADAPTERS:-"guarded row_locks repeatable_read serializable none"}
for adapter in $ADAPTERS; do
  FLASHSALE_INVENTORY_ADAPTER=$adapter FLASHSALE_DB_POOL_SIZE=20 \
    uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4 --port 8000 \
    --log-level warning --no-access-log &
  api=$!
  curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null http://localhost:8000/docs
  for rate in 250 1000 2000; do for rep in 1 2 3; do
    ADAPTER=$adapter loadtest/run_holds.sh "m1-c-$adapter-r$rate-$rep" "$rate" 5s 100 >/dev/null 2>&1 \
      || echo "FAILED m1-c-$adapter-r$rate-$rep"
  done; done
  for rate in 500 1000 2000 3000; do for rep in 1 2; do
    ADAPTER=$adapter loadtest/run_holds.sh "m1-x-$adapter-r$rate-$rep" "$rate" 5s 10000000 >/dev/null 2>&1 \
      || echo "FAILED m1-x-$adapter-r$rate-$rep"
  done; done
  kill "$api"; wait "$api" 2>/dev/null
  echo "done: $adapter"
done
