#!/usr/bin/env bash
# M2: the guarded hold in pgbench, direct to Postgres vs through PgBouncer (transaction mode).
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=loadtest/results/m2-pgbench-pgbouncer.txt; : > "$OUT"
PG="docker compose exec -T -e PGPASSWORD=flashsale postgres"
docker compose cp loadtest/pgbench/guarded.sql postgres:/tmp/guarded.sql >/dev/null
for route in direct pgbouncer; do
  hostopt=""; [ "$route" = pgbouncer ] && hostopt="-h pgbouncer -p 6432"
  for clients in 8 32 64 128; do
    drop=$(uuidgen | tr 'A-Z' 'a-z')
    $PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$drop', 100000000, 100000000, 0, 0)" >/dev/null
    res=$($PG pgbench $hostopt -U flashsale -n -M prepared -T 10 -c "$clients" -j 8 \
      -D drop="$drop" -f /tmp/guarded.sql flashsale 2>&1) || { echo "$route c=$clients FAILED: $(echo "$res" | tail -2)" | tee -a "$OUT"; continue; }
    echo "$route clients=$clients tps=$(echo "$res" | awk '/^tps/ {print int($3)}') latency_avg_ms=$(echo "$res" | awk '/^latency average/ {print $4}')" | tee -a "$OUT"
  done
done
