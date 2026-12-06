#!/usr/bin/env bash
# M2 store benchmark in pgbench (no Python, no HTTP): single row vs 8 shards vs unit pool,
# with and without an emulated 1 ms commit (pg_sleep while holding locks). Direct to Postgres.
# Usage: loadtest/pgbench/m2_run.sh  -> loadtest/results/m2-pgbench.txt
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=loadtest/results/m2-pgbench.txt; : > "$OUT"
PG="docker compose exec -T postgres"
for f in m2_single m2_sharded m2_units; do
  docker compose cp "loadtest/pgbench/$f.sql" "postgres:/tmp/$f.sql" >/dev/null 2>&1
done
mkpool() {  # $1=layout $2=drop
  case $1 in
    single)  $PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$2', 100000000, 100000000, 0, 0, now(), 'single')" ;;
    sharded) $PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$2', 100000000, 0, 0, 0, now(), 'sharded');
             INSERT INTO inventory.stock_shards SELECT '$2', g, 12500000, 0, 0 FROM generate_series(0, 7) g" ;;
    units)   $PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$2', 400000, 0, 0, 0, now(), 'units');
             INSERT INTO inventory.stock_units (drop_id, unit_no, state) SELECT '$2', g, 'available' FROM generate_series(1, 400000) g" ;;
  esac >/dev/null
}
for delay in 0 0.001; do
  for layout in single sharded units; do
    for clients in 8 32 64; do
      drop=$(uuidgen | tr 'A-Z' 'a-z'); mkpool "$layout" "$drop"
      res=$($PG pgbench -U flashsale -n -M prepared -T 8 -c "$clients" -j 8 \
        -D drop="$drop" -D delay="$delay" -f "/tmp/m2_$layout.sql" flashsale 2>&1)
      echo "delay=${delay}s layout=$layout clients=$clients tps=$(echo "$res" | awk '/^tps/ {print int($3)}') latency_avg_ms=$(echo "$res" | awk '/^latency average/ {print $4}') failed=$(echo "$res" | awk '/failed transactions/ {print $4}')" | tee -a "$OUT"
    done
  done
done
