#!/usr/bin/env bash
# GSB1109-PERSONAL-60167 一键复现：生成源夹具 -> 最少改派交付 -> Uproot 独立校验
# -> source2 拒绝改派冲突演示 -> 工具自检 -> 产物哈希清单。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="$(dirname "$HERE")"
if [ -x "$WS/.venv/bin/python" ]; then
  PY="$WS/.venv/bin/python"
else
  PY="$(command -v python3)"
fi

echo "== [1/6] 生成 source1/source2 源 ROOT 夹具 =="
"$PY" "$HERE/make_fixtures.py"

echo "== [2/6] 执行最少改派合库交付 =="
"$PY" "$HERE/deliver.py"

echo "== [3/6] 用 Uproot 独立重开校验三张票与未授权坐标 =="
"$PY" "$HERE/verify.py" 2>&1 | tee "$HERE/dist/verify_output.txt"

echo "== [4/6] source2 拒绝改派：路径与周期冲突演示 =="
"$PY" "$HERE/strict_demo.py" 2>&1 | tee "$HERE/dist/strict_conflict_output.txt"

echo "== [5/6] 工具链 pytest 自检 =="
"$PY" -m pytest "$HERE/tests" -q --basetemp="$HERE/.pytest_tmp" 2>&1 | tee "$HERE/dist/selftest_output.txt"

echo "== [6/6] 生成产物 SHA256SUMS =="
( cd "$HERE/dist" && shasum -a 256 \
    merged_instrument_library.root \
    approved_bodies.tar.gz \
    checklist.csv \
    manifest.json \
    verification_report.json \
    strict_conflict_report.json \
    strict_conflict_output.txt \
    verify_output.txt \
    selftest_output.txt > SHA256SUMS )

echo "全部步骤完成。产物目录: $HERE/dist"
