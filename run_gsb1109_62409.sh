#!/usr/bin/env bash
# Reopenable end-to-end entry point for GSB1109-PERSONAL-62409.
# Run this OUTSIDE the confined GSB worker seatbelt profile (e.g. the
# collector/reviewer shell) so the question package tree is readable.
set -euo pipefail

WORKSPACE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$WORKSPACE"

PACKAGE="${BERDIFF_PACKAGE:-/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62409}"
OUT="berdiff-output/GSB1109-PERSONAL-62409"

if [[ -x ".venv/bin/python" ]]; then
  PY=".venv/bin/python"
else
  PY="python3"
fi

echo "==> Python: $($PY --version 2>&1)"
echo "==> Unit tests"
"$PY" -m unittest berdiff.tests.test_berdiff

echo "==> Compare package: $PACKAGE"
"$PY" -m berdiff.cli run --package "$PACKAGE" --out "$OUT" --revision all --force

echo "==> Reopen verification"
"$PY" -m berdiff.cli verify --report "$OUT/berdiff-report-v1.json" --package-root "$PACKAGE" --output "$OUT/berdiff-verify-v1.rerun.json" || true
"$PY" -m berdiff.cli verify --report "$OUT/berdiff-report-v2.json" --package-root "$PACKAGE" --output "$OUT/berdiff-verify-v2.rerun.json" || true

echo "==> Done. Reports:"
ls -la "$OUT"/*.md "$OUT"/*.json 2>/dev/null || true
