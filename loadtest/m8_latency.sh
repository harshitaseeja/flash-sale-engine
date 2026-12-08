#!/usr/bin/env bash
# M8 Q1 (docs/04-validation-plan.md §3.1): hold throughput vs real commit latency. A synchronous
# standby behind Toxiproxy adds a round trip to every commit (D-040); pgbench drives M2's sharded
# hold statement (no pg_sleep) from its own cores. Output: loadtest/results/m8-latency-holds.txt
set -uo pipefail
cd "$(dirname "$0")/.."
. loadtest/m8_env.sh
OUT=${OUT:-loadtest/results/m8-latency-holds.txt}; : > "$OUT"
CLIENTS=${CLIENTS:-128}; SECS=${SECS:-10}
mkpool() {  # $1 = drop, $2 = shards
  PSQL -c "INSERT INTO inventory.stock_pools VALUES ('$1', 100000000, 0, 0, 0, now(), 'sharded');
           INSERT INTO inventory.stock_shards SELECT '$1', g, 100000000 / $2, 0, 0 FROM generate_series(0, $2 - 1) g" >/dev/null
}
for rtt in ${RTTS:-off 0 1 2 4 8}; do
  set_commit_latency "$rtt" || exit 1
  commit_ms=$(measure_commit_ms 2>/dev/null)
  for shards in ${SHARDS_LIST:-1 16 32 64}; do
    drop=$(uuidgen | tr 'A-Z' 'a-z'); mkpool "$drop" "$shards"
    res=$(docker run --rm --network $NET --cpuset-cpus=4-5 -e PGPASSWORD=flashsale \
      -v "$PWD/loadtest/pgbench:/b:ro" postgres:18 \
      pgbench -h postgres -U flashsale -n -M prepared -T "$SECS" -c "$CLIENTS" -j 4 \
        -D drop="$drop" -D delay=0 -f /b/m2_sharded.sql flashsale 2>&1)
    echo "rtt=$rtt commit_ms=$commit_ms shards=$shards clients=$CLIENTS tps=$(echo "$res" | awk '/^tps/ {print int($3)}') latency_avg_ms=$(echo "$res" | awk '/^latency average/ {print $4}') failed=$(echo "$res" | awk '/failed transactions/ {print $4}')" | tee -a "$OUT"
  done
done
set_commit_latency off
