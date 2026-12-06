#!/usr/bin/env bash
# DB-only hot-row ceiling: pgbench inside the Postgres container, no Python, no HTTP.
# Usage: loadtest/pgbench/run.sh   -> loadtest/results/m1-pgbench.txt
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=loadtest/results/m1-pgbench.txt; : > "$OUT"
PG="docker compose exec -T postgres"
for script in guarded row_locks; do
  docker compose cp "loadtest/pgbench/$script.sql" postgres:/tmp/$script.sql >/dev/null
done
for script in guarded row_locks guarded_async_commit; do
  file=${script%_async_commit}
  opts=""; [ "$script" = guarded_async_commit ] && opts="-c synchronous_commit=off"
  for clients in 1 8 32 64; do
    drop=$(uuidgen | tr 'A-Z' 'a-z')
    $PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$drop', 100000000, 100000000, 0, 0)" >/dev/null
    res=$($PG env PGOPTIONS="$opts" pgbench -U flashsale -n -M prepared -T 10 -c "$clients" \
      -j "$clients" -D drop="$drop" -f "/tmp/$file.sql" flashsale 2>&1)
    tps=$(echo "$res" | awk '/^tps/ {print int($3)}')
    lat=$(echo "$res" | awk '/^latency average/ {print $4}')
    echo "$script clients=$clients tps=$tps latency_avg_ms=$lat" | tee -a "$OUT"
  done
done
