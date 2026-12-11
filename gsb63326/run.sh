#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
.venv/bin/python gsb63326/demo.py
.venv/bin/python gsb63326/verify.py
.venv/bin/python -m pytest -q batch_reconcile/tests \
  pymysql/tests/test_nextset_streaming.py -o addopts=''
