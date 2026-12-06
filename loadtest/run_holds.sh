#!/usr/bin/env bash
# Usage: loadtest/run_holds.sh TAG RATE [DURATION] [STOCK]   (env ADAPTER labels the result)
# Needs: `docker compose up -d` and the API running on :8000. Writes loadtest/results/TAG.*.json
set -euo pipefail
cd "$(dirname "$0")/.."
TAG=$1 RATE=$2 DURATION=${3:-5s} STOCK=${4:-100}
DROP_ID=$(uuidgen | tr 'A-Z' 'a-z')
# k6 gets its own CPUs inside the Docker VM, away from Postgres (pinned to 0-3 in compose).
docker run --rm -i --cpuset-cpus="${K6_CPUS:-4-5}" \
  -v "$PWD/loadtest:/scripts:ro" -v "$PWD/loadtest/results:/out" \
  -e TAG="$TAG" -e RATE="$RATE" -e DURATION="$DURATION" -e STOCK="$STOCK" -e DROP_ID="$DROP_ID" -e ADAPTER="${ADAPTER:-unknown}" \
  grafana/k6:2.4.0 run --quiet /scripts/holds.js
curl -s "http://localhost:8000/drops/$DROP_ID/stock/audit" | tee "loadtest/results/$TAG.audit.json"
echo
