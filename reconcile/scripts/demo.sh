#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$ROOT/.repro"
RUBY_BIN="${RUBY:-ruby}"

rm -rf "$WORK"
mkdir -p "$WORK"

echo "== 1/4 第 1 轮审阅：仅 HO-001（W1 最小样，回执缺一截）"
"$RUBY_BIN" "$ROOT/bin/reconcile" run \
  --case "$ROOT/input/cases/minimal-ambiguous/case.rev1.json" \
  --review-id REV-GSB1109-43866-001 \
  --workdir "$WORK"

echo "== 2/4 增量重核：补入 HO-002（W2 另一区间队列账）"
"$RUBY_BIN" "$ROOT/bin/reconcile" recheck \
  --case "$ROOT/input/cases/minimal-ambiguous/case.rev2.json" \
  --base-review REV-GSB1109-43866-001 \
  --review-id REV-GSB1109-43866-002 \
  --workdir "$WORK"

echo "== 3/4 完整回执对照用例（应锁定甲 A/B 各一次）"
"$RUBY_BIN" "$ROOT/bin/reconcile" run \
  --case "$ROOT/input/cases/minimal-strong/case.json" \
  --review-id REV-STRONG-43866-001 \
  --workdir "$WORK"

echo "== 4/4 台账哈希链校验"
"$RUBY_BIN" "$ROOT/bin/reconcile" verify --workdir "$WORK"

echo
echo "复跑完成，报告位于: $WORK/reviews/<审阅号>/reconciliation.md"
