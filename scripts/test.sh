#!/usr/bin/env bash
# All suites. No network, no devices -- everything here is pure.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
fail=0
for t in "$ROOT"/tests/test_*.py; do
  printf '%-26s ' "$(basename "$t")"
  if out=$("$PY" "$t" 2>&1); then echo "${out##*$'\n'}"; else
    echo "FAILED"; echo "$out" | grep -A1 FAIL; fail=1
  fi
done
exit $fail
