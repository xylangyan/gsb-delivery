#!/usr/bin/env bash
# GSB1109-PERSONAL-43889 真实材料包复跑入口。
#
# 题目录默认取本脚本上两级（workspace/gsb-handoff -> workspace -> 题目录）。
# 在拥有题目录读权限的环境（维护人机器 / 评审 danger-full-access）执行：
#
#   ./gsb-handoff/run-real.sh inventory
#   ./gsb-handoff/run-real.sh solve --remove-source <真实源名> --keep-source <同源> \
#       [--cloud-root <云区根>] [--idc-root <机房根>] \
#       [--cloud-path <路径>] [--idc-path <路径>] [--task3-path <路径>]
#   ./gsb-handoff/run-real.sh selftest
#
# 沙箱内的 agent 进程读不到题目录（seatbelt 仅放行 workspace），
# 因此本脚本的 solve/inventory 需要在沙箱外运行；selftest 不依赖题目录。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="$(cd "$HERE/.." && pwd)"
QUESTION_DIR="$(cd "$HERE/../.." && pwd)"
RUBY="${RUBY_BIN:-/Users/guo/.local/share/mise/installs/ruby/4.0.7/bin/ruby}"

MODE="${1:-selftest}"
shift || true

case "$MODE" in
  selftest)
    exec "$RUBY" "$HERE/optimizer.rb" --selftest
    ;;
  inventory)
    exec "$RUBY" "$HERE/optimizer.rb" --inventory --bundle-dir "${BUNDLE_DIR:-$QUESTION_DIR}" "$@"
    ;;
  solve)
    exec "$RUBY" "$HERE/optimizer.rb" --bundle-dir "${BUNDLE_DIR:-$QUESTION_DIR}" "$@"
    ;;
  *)
    echo "用法: $0 {selftest|inventory|solve} [optimizer 参数...]" >&2
    exit 2
    ;;
esac
