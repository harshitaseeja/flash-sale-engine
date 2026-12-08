#!/usr/bin/env bash
# M8 TC-4 A/B: the reserve call alone (POST /checkout) at fixed arrival rates, old image vs new,
# with and without emulated commit latency. checkout-api gets 4 workers on cores 6-9.
# Output: loadtest/results/m8-reserve.txt (client p50/p99 and server-side buckets per run)
set -uo pipefail
cd "$(dirname "$0")/.."
. loadtest/m8_env.sh
export COMPOSE_PROFILES=standby,apps CHECKOUT_CPUS=6-9 ADMISSION_CPUS=8-9
R=loadtest/results; OUT=$R/m8-reserve.txt
secret=$(.venv/bin/python -c "from flashsale.entrypoints.settings import Settings; print(Settings().platform_secret)")
for rep in $(seq 1 ${REPS:-2}); do
for rtt in ${RTTS:-off 4}; do
  # Alternate which image goes first, so neither always runs on the warmer, fuller database.
  if [ $((rep % 2)) = 1 ]; then images="pre-tc4 local"; else images="local pre-tc4"; fi
  for image in $images; do
    set_commit_latency "$rtt" || exit 1
    # Same starting data for every block: empty sale tables (M8 scratch database only).
    PSQL -c "TRUNCATE inventory.hold_allocations, inventory.holds, checkout.reservations" >/dev/null
    APP_IMAGE=flashsale-app:$image docker compose up -d --force-recreate gateway checkout-api admission-api relay ticker sweeper >/dev/null 2>&1
    wait_http localhost:8000/docs && wait_http localhost:8001/docs || exit 1
    drop=$(uv run python loadtest/m3_setup.py 1000000 100 1) || exit 1
    d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop"); sleep 3
    # Warm-up, discarded: first requests after a restart pay for imports, pools and statement caches.
    docker run --rm -i --network $NET --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" \
      -e TAG=m8-reserve-warmup -e DROP_ID="$d" -e PLATFORM_SECRET="$secret" -e RATE=50 -e DURATION=10s \
      -e CHECKOUT_URL=http://checkout-api:8000 grafana/k6:2.4.0 run --quiet /scripts/m6_reserve.js >/dev/null 2>&1
    for rate in ${RATES:-100 200 400}; do
      out=$(docker run --rm -i --network $NET --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" \
        -e TAG="m8-reserve-$image-rtt$rtt-r$rate" -e DROP_ID="$d" -e PLATFORM_SECRET="$secret" -e RATE=$rate \
        -e CHECKOUT_URL=http://checkout-api:8000 grafana/k6:2.4.0 run --quiet /scripts/m6_reserve.js 2>&1 | grep -v '^time=' | tail -1)
      echo "rep=$rep image=$image rtt=$rtt $out" | tee -a "$OUT"
    done
  done
done
done
set_commit_latency off
