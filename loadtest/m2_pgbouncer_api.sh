#!/usr/bin/env bash
# M2: guarded adapter through the API, direct vs PgBouncer, 4 and 8 uvicorn workers.
# Stock never runs out, so every request writes the hot row. Errors from the API go to a log.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=loadtest/results/m2-pgbouncer-api.log; : > "$LOG"
run_api() {  # $1=db url  $2=workers
  FLASHSALE_DATABASE_URL=$1 FLASHSALE_INVENTORY_ADAPTER=guarded FLASHSALE_DB_POOL_SIZE=20 \
    uv run uvicorn flashsale.entrypoints.checkout_api:app --workers "$2" --port 8000 \
    --log-level warning --no-access-log >>"$LOG" 2>&1 &
  api=$!
  curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null http://localhost:8000/docs
}
for cfg in "direct 4 5432" "pgbouncer 4 6432" "pgbouncer 8 6432"; do
  set -- $cfg; route=$1 workers=$2 port=$3
  run_api "postgresql+asyncpg://flashsale:flashsale@localhost:$port/flashsale" "$workers"
  for rate in 2000 3000; do for rep in 1 2; do
    ADAPTER=guarded loadtest/run_holds.sh "m2-pgb-$route-w$workers-r$rate-$rep" "$rate" 5s 10000000 \
      >/dev/null 2>&1 || echo "FAILED m2-pgb-$route-w$workers-r$rate-$rep"
  done; done
  kill "$api"; wait "$api" 2>/dev/null
done
echo "prepared-statement errors in API log: $(grep -ci 'prepared statement' "$LOG")"
echo "other errors in API log: $(grep -ciE 'error|exception' "$LOG")"
