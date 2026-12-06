#!/usr/bin/env bash
# Build the inspection sample KMLs and run the local readback acceptance gate.
# Prefers the repository virtualenv (Python 3.12, stdlib-only checker); falls
# back to the system python3 which has pytest for the broader suite.
set -euo pipefail
cd "$(dirname "$0")/../.."

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
else
  PY="python3"
fi

"$PY" samples/inspection/build_sample.py
echo
echo "Running pytest suite (if pytest is available)..."
if "$PY" -m pytest --version >/dev/null 2>&1; then
  "$PY" -m pytest tests/test_inspection.py -q
else
  echo "($PY has no pytest; the 41-check readback gate above already covers the matrix)"
fi
