#!/usr/bin/env bash
# GSB1109-PERSONAL-62294 一键复现：求解生成数据包/清单/报告，再用本机 DataFlows Flow 复核。
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/../.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

echo "== 使用 Python: $PY =="
"$PY" "$DIR/solve.py"
"$PY" "$DIR/verify_with_flow.py"

echo
echo "全部完成。关键产物："
echo "  $DIR/deliverables/old_port/"
echo "  $DIR/deliverables/new_port/"
echo "  $DIR/deliverables/delivery_manifest.json"
echo "  $DIR/reports/solution_report.md"
echo "  $DIR/reports/reference_map.md"
