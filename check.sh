#!/usr/bin/env bash
# Local CI (there is no remote, so no hosted CI): lint, format, types, import contracts, tests.
# Usage: ./check.sh          -> everything on the pinned Python (3.14)
#        ./check.sh --315    -> also run the test suite on Python 3.15 (ADR-0007 §1)
set -euo pipefail
cd "$(dirname "$0")"
step() { printf '\n== %s\n' "$*"; }
step "ruff lint";        uv run ruff check .
step "ruff format";      uv run ruff format --check .
step "mypy --strict";    uv run mypy
step "import contracts"; uv run lint-imports
step "tests (3.14)";     uv run pytest -q
if [[ "${1:-}" == "--315" ]]; then
  step "tests (3.15)"
  uv run --python 3.15 --isolated --with-editable . --group dev pytest -q
fi
printf '\nall checks passed\n'
