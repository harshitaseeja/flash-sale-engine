#!/usr/bin/env bash
# M8 Q2 (docs/04-validation-plan.md §3.2): M6's full sale (2,000 buyers, 100 units), with the
# APIs in containers. MODE=coloc puts admission-api and checkout-api on the same four cores (6-9);
# MODE=iso gives each its own pair (D-041). Same rates, same harness; only the cpusets differ.
# Usage: MODE=iso RUN=1 [RTT=off|0|1|...] loadtest/m8_nfr.sh
set -uo pipefail
cd "$(dirname "$0")/.."
. loadtest/m8_env.sh
export COMPOSE_PROFILES=standby,apps
MODE=${MODE:-iso}; RUN=${RUN:-1}; RTT=${RTT:-off}; R=loadtest/results
TAG="m8-nfr-$MODE-rtt$RTT-$RUN"
case $MODE in
  coloc) export CHECKOUT_CPUS=6-9 ADMISSION_CPUS=6-9 ;;
  iso)   export CHECKOUT_CPUS=6-7 ADMISSION_CPUS=8-9 ;;
esac
set_commit_latency "$RTT" || exit 1
# Fresh API containers: empty Prometheus directories, so each run's histograms are its own.
docker compose up -d --force-recreate gateway checkout-api admission-api relay ticker sweeper >/dev/null 2>&1
wait_http localhost:8000/docs && wait_http localhost:8001/docs || exit 1
drop=$(uv run python loadtest/m3_setup.py 100 50 10 1 2 3) || { echo 'drop setup failed' >&2; exit 1; }
d=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['drop_id'])" "$drop")
envs=$(python3 -c "import json,sys; d=json.loads(sys.argv[1]); print(f\"-e DROP_ID={d['drop_id']} -e MERCHANT_ID={d['merchant_id']} -e SECRET={d['secret']}\")" "$drop")
docker run --rm -i --network $NET --cpuset-cpus=4-5 -v "$PWD/loadtest:/scripts:ro" -v "$PWD/$R:/out" -e TAG="$TAG" \
  -e BUYERS=2000 -e ADMISSION_URL=http://admission-api:8001 -e CHECKOUT_URL=http://checkout-api:8000 $envs \
  grafana/k6:2.4.0 run --quiet /scripts/m4_flow.js > "$R/$TAG.k6.log" 2>&1
grep -oE 'error at [^"]{0,200}' "$R/$TAG.k6.log" | sort | uniq -c > "$R/$TAG-errors.txt" || true
flow=$(grep -v '^time=' "$R/$TAG.k6.log" | tail -1)
check=$(uv run python loadtest/m4_check.py "$d" | python3 -c "import json,sys; d=json.load(sys.stdin); print('oversold', d['inventory']['oversold_by'], 'problems', len(d['inventory']['problems']), 'reconcile', len(d['reconcile']), 'payments', d['payments'])")
uv run python loadtest/m6_p99.py http://localhost:8000/metrics > "$R/$TAG-checkout-p99.json"
uv run python loadtest/m6_p99.py http://localhost:8001/metrics > "$R/$TAG-admission-p99.json"
python3 - "$R/$TAG" "$flow" "$check" <<'PY'
import json, sys
base, flow, check = sys.argv[1:]
c = json.load(open(base + "-checkout-p99.json")); a = json.load(open(base + "-admission-p99.json"))
f = json.loads(flow)
pick = lambda d, k: d.get(k, {}).get("p99_le_ms")
print(json.dumps({"tag": base.split("/")[-1],
  "reserve_p99_le": pick(c, "POST /checkout"), "pay_p99_le": pick(c, "POST /reservations/{reservation_id}/pay"),
  "serving_p99_le": pick(a, "GET /a/drops/{drop_id}/serving"), "join_p99_le": pick(a, "POST /a/drops/{drop_id}/join"),
  "admit_p99_le": pick(a, "POST /a/drops/{drop_id}/admit"),
  "confirmed": f["confirmed"], "errors": f["errors"], "gave_up": f["gave_up"], "http_reqs": f["http_reqs"], "check": check}))
PY
