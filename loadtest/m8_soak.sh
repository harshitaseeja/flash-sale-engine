#!/usr/bin/env bash
# M8 Q7 (docs/04-validation-plan.md §3.6): soak the sharded adapter's linearizability test with a new
# seed every batch, alternating a fresh container (fast commits) and the M8 primary behind a 2 ms
# synchronous standby (slow commits change the interleavings). Failing histories are saved to
# .test-failures/ by the test itself (D-013). Usage: HOURS=6 loadtest/m8_soak.sh
set -uo pipefail
cd "$(dirname "$0")/.."
. loadtest/m8_env.sh
OUT=loadtest/results/m8-soak.txt; : > "$OUT"
end=$(( $(date +%s) + ${HOURS:-6} * 3600 )); batch=0; rounds=${ROUNDS:-300}
while [ "$(date +%s)" -lt "$end" ]; do
  batch=$((batch + 1))
  for mode in fast slow; do
    if [ $mode = slow ]; then
      set_commit_latency 2 >/dev/null 2>&1 || { echo "batch $batch: standby not ready" >> "$OUT"; continue; }
      export FLASHSALE_TEST_PG_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale
    else
      set_commit_latency off >/dev/null 2>&1; unset FLASHSALE_TEST_PG_URL
    fi
    res=$(LINEARIZABILITY_ROUNDS=$rounds LINEARIZABILITY_SEED="soak-$batch-$mode-$RANDOM" \
      uv run pytest -q -p no:cacheprovider tests/inventory/test_postgres_linearizable.py -k sharded 2>&1 | tail -1)
    echo "$(date '+%H:%M') batch=$batch mode=$mode rounds=$rounds $res" | tee -a "$OUT"
  done
done
set_commit_latency off >/dev/null 2>&1
echo "total rounds: $(grep -c passed "$OUT") passing batches x $rounds; failures: $(grep -c failed "$OUT"); setup errors: $(grep -c " error" "$OUT")" | tee -a "$OUT"
