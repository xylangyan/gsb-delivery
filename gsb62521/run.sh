#!/usr/bin/env bash
# Reproduce every GSB1109-PERSONAL-62521 work order and the acceptance report.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="$(cd "${HERE}/.." && pwd)"
PYTHON="${WORKSPACE}/.venv/bin/python"
if [[ ! -x "${PYTHON}" ]]; then
  PYTHON="$(command -v python3)"
fi

cd "${WORKSPACE}"
echo "==> Running canonical acceptance matrix"
"${PYTHON}" "${HERE}/run_all.py"
echo "==> Running generalized 6-card / two-shell demo"
"${PYTHON}" "${HERE}/generate_demo.py" >/dev/null
echo "==> Running solver test suite"
"${PYTHON}" -m pytest qnamerepair/tests/test_solver.py -o addopts="" -q
echo "All reproduction steps completed."
