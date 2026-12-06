#!/usr/bin/env bash
# M2 follow-ups: (1) more shards under the emulated slow commit; (2) 60 s runs to see whether
# the unit pool or the shards degrade over time (dead tuples, index churn).
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=loadtest/results/m2-pgbench-extra.txt; : > "$OUT"
PG="docker compose exec -T postgres"
bench() { $PG pgbench -U flashsale -n -M prepared "$@" flashsale 2>&1; }
for shards in 16 32; do for clients in 32 64; do
  drop=$(uuidgen | tr A-Z a-z); per=$((100000000 / shards))
  $PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$drop', 100000000, 0, 0, 0, now(), 'sharded');
    INSERT INTO inventory.stock_shards SELECT '$drop', g, $per, 0, 0 FROM generate_series(0, $((shards - 1))) g" >/dev/null
  res=$(bench -T 8 -c "$clients" -j 8 -D drop="$drop" -D delay=0.001 -f /tmp/m2_sharded.sql)
  echo "delay=0.001s layout=sharded shards=$shards clients=$clients tps=$(echo "$res" | awk '/^tps/ {print int($3)}')" | tee -a "$OUT"
done; done
drop=$(uuidgen | tr A-Z a-z)
$PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$drop', 2000000, 0, 0, 0, now(), 'units');
  INSERT INTO inventory.stock_units (drop_id, unit_no, state) SELECT '$drop', g, 'available' FROM generate_series(1, 2000000) g" >/dev/null
echo "units, 60 s, no delay, 32 clients:" | tee -a "$OUT"
bench -T 60 -P 10 -c 32 -j 8 -D drop="$drop" -D delay=0 -f /tmp/m2_units.sql | grep -E '^progress' | tee -a "$OUT"
drop=$(uuidgen | tr A-Z a-z)
$PG psql -qU flashsale -c "INSERT INTO inventory.stock_pools VALUES ('$drop', 100000000, 0, 0, 0, now(), 'sharded');
  INSERT INTO inventory.stock_shards SELECT '$drop', g, 12500000, 0, 0 FROM generate_series(0, 7) g" >/dev/null
echo "sharded(8), 60 s, no delay, 32 clients:" | tee -a "$OUT"
bench -T 60 -P 10 -c 32 -j 8 -D drop="$drop" -D delay=0 -f /tmp/m2_sharded.sql | grep -E '^progress' | tee -a "$OUT"
