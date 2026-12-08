#!/usr/bin/env bash
# M8 Q6 (docs/04-validation-plan.md §3.5): the primary dies mid-sale; the synchronous standby is
# promoted and the "db" name moves to it, as a managed database's DNS flip would. Apps address the
# database as "db". Destructive for the local primary: recreate postgres + standby afterwards.
set -uo pipefail
cd "$(dirname "$0")/.."
. loadtest/m8_env.sh
export COMPOSE_PROFILES=standby,apps CHECKOUT_CPUS=6-9 ADMISSION_CPUS=6-9 DB_HOST=db
R=loadtest/results; TAG=m8-failover; AT=${AT:-30}
set_commit_latency 0 || exit 1   # synchronous, so an acknowledged commit is already on the standby
docker compose up -d --force-recreate gateway checkout-api admission-api relay ticker sweeper >/dev/null 2>&1
wait_http localhost:8000/docs && wait_http localhost:8001/docs || exit 1
drop=$(uv run python loadtest/m3_setup.py 100 50 10 1 2 3) || exit 1
d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
envs=$(python3 -c "import json,sys; d=json.loads(sys.argv[1]); print(f\"-e DROP_ID={d['drop_id']} -e MERCHANT_ID={d['merchant_id']} -e SECRET={d['secret']}\")" "$drop")
docker run --rm -i --network $NET --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG="$TAG" \
  -e BUYERS=2000 -e ADMISSION_URL=http://admission-api:8001 -e CHECKOUT_URL=http://checkout-api:8000 $envs \
  grafana/k6:2.4.0 run --quiet /scripts/m4_flow.js > "$R/$TAG.k6.log" 2>&1 &
k6=$!
sleep "$((10 + AT))"   # the sale opens 10 s after setup
t0=$(date +%s)
echo "== +${AT}s: kill -9 the primary, promote the standby, move 'db'"
docker compose kill -s KILL postgres >/dev/null 2>&1
docker compose exec -T standby psql -qAtU flashsale -d flashsale -c "select pg_promote(wait => true)"
docker compose exec -T standby psql -qAtU flashsale -d flashsale \
  -c "ALTER SYSTEM SET synchronous_standby_names = ''" -c "select pg_reload_conf()" >/dev/null
sb=$(docker compose ps -q standby)
docker network disconnect $NET "$sb" && docker network connect --alias db --alias standby $NET "$sb"
echo "failover took $(( $(date +%s) - t0 )) s (kill → promoted → name moved)"
wait $k6
grep -oE 'error at [^"]{0,200}' "$R/$TAG.k6.log" | sort | uniq -c > "$R/$TAG-errors.txt" || true
grep -v '^time=' "$R/$TAG.k6.log" | tail -1
sleep 15   # let the sweeper and relay finish anything left in flight
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5433/flashsale \
  uv run python loadtest/m4_check.py "$d" | python3 -c "import json,sys; d=json.load(sys.stdin); print('oversold', d['inventory']['oversold_by'], 'problems', d['inventory']['problems'], 'reconcile', d['reconcile'], 'reservations', d['reservations'], 'payments', d['payments'], 'open obligations', d['open_obligations'])"
echo "-- 5xx and tracebacks per role:"
for s in checkout-api admission-api relay ticker sweeper; do
  echo "$s: tracebacks $(docker compose logs $s 2>&1 | grep -c Traceback)"
done
uv run python loadtest/m6_p99.py http://localhost:8000/metrics /checkout /pay > "$R/$TAG-checkout-p99.json"
python3 - "$R/$TAG-checkout-p99.json" <<'PY'
import json,sys; d=json.load(open(sys.argv[1])); [print(k, v) for k, v in d.items()]
PY
echo "-- responses by status, checkout-api (server-side):"
curl -s localhost:8000/metrics | python3 -c "
import sys, re, collections
c = collections.Counter()
for l in sys.stdin:
    if l.startswith('flashsale_http_request_seconds_count'):
        c[re.search(r'status=\"(\d+)\"', l).group(1)] += float(l.split()[-1])
print(dict(sorted((k, int(v)) for k, v in c.items())))"
