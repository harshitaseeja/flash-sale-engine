#!/usr/bin/env bash
# M8 Q5 (docs/04-validation-plan.md §3.4): origin load behind a 1 s edge cache, with and without
# request collapsing (proxy_cache_lock). Origin req/s comes from admission-api's own histogram.
set -uo pipefail
cd "$(dirname "$0")/.."
. loadtest/m8_env.sh
export COMPOSE_PROFILES=standby,apps,cdn CHECKOUT_CPUS=6-7 ADMISSION_CPUS=8-9
R=loadtest/results; SECS=${SECS:-30}
docker compose up -d admission-api checkout-api gateway relay ticker sweeper >/dev/null 2>&1
wait_http localhost:8000/docs && wait_http localhost:8001/docs || exit 1
drop=$(uv run python loadtest/m3_setup.py 1000 100 1) || { echo 'drop setup failed' >&2; exit 1; }; d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
origin_count() { uv run python loadtest/m6_p99.py http://localhost:8001/metrics /serving | python3 -c "import json,sys; d=json.load(sys.stdin); print(sum(v['count'] for v in d.values()))"; }
for lock in ${LOCKS:-on off swr}; do
  extra=""; l=$lock
  if [ "$lock" = swr ]; then l=on; extra="proxy_cache_use_stale updating; proxy_cache_background_update on;"; fi
  CACHE_LOCK=$l CACHE_EXTRA="$extra" docker compose up -d --force-recreate cdn >/dev/null 2>&1; sleep 2
  for rate in ${RATES:-5000 10000}; do
    before=$(origin_count)
    out=$(docker run --rm -i --network $NET --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" \
      -e TAG="m8-cdn-lock$lock-r$rate" -e DROP_ID="$d" -e RATE=$rate -e DURATION=${SECS}s \
      grafana/k6:2.4.0 run --quiet /scripts/m8_cdn.js 2>&1 | grep -v '^time=' | tail -1)
    after=$(origin_count)
    echo "lock=$lock rate=$rate origin_reqs=$((after - before)) origin_rps=$(python3 -c "print(round(($after - $before) / $SECS, 1))") $out" | tee -a "$R/m8-cdn.txt"
  done
done
