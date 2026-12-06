# 合成夹具包 `gsb-handoff`

本目录是 GSB1109-PERSONAL-60100 的自包含合成夹具，所有主机（`*.gsb`）、
路径与时钟（逻辑秒偏移，锚点 Unix `1893456000` = 2030-01-01T00:00:00Z）
均为虚构，无任何网络请求。由 `GsbHandoff::Builder` 生成：

```bash
ruby ../../verify.rb build     # 在仓库根目录执行；本目录会被重新生成
```

## 文件

- `handoff/cookies.txt` — 标准交接件，由未修改的 `HTTP::CookieJar::CookiestxtSaver`
  写出（七列 cookies.txt，到期为整数秒）。4005 行 = 1 行头 + 4004 条记录。
  记录按域分块物理排列，4000 条常规记录（`bulk-a/b/c.gsb`，1000/1000/2000）
  夹着两组同名同路径的少数组：
  - G1 题面示例：记录 #1001 = A（`.g1-parent.gsb`，`pair`，created 100.5，
    Max-Age 3 → 真实到期 103.5，文件列 103）；#1002 = B（`child.g1-parent.gsb`，
    host-only，created 101.5，值 `aaa-B-child` 早于 A 的 `zzz-A-parent`）。
  - G2 更正组：#2003 = A2（`.g2-root.gsb` `/app`，created 500.25，Max-Age 10 →
    510.25，文件列 510）；#2004 = B2（`app.g2-root.gsb`，created 501.75）。
- `handoff/cookies.unvisited.txt` — 与 `cookies.txt` 字节相同（SHA-256 一致）的
   pristine 副本，供“从未访问的导出件开班”班次 S3 使用；补件绑定按出现号+字节
  坐标内容寻址，对两份文件同样有效。
- `bindings.json` — 每条记录的 `record_no`（Cookie 记录出现号，1-based）、
  `line_no`、`byte_start/byte_end`、`sha256`、身份字段与精确真值 `precise`。
- `permissions.json` — 4010 条许可，数组顺序即登记顺序（`seq` 1-based）。
  前 10 条覆盖 G1/G2 少数组（含唯一覆盖 A 真实到期的 `P-A-EXP`、
  整组批许可 `P-G2-BATCH`、同值重叠与冲突值诱饵）；后 4000 条是常规记录的
  单条许可，仅供规模/复杂度验证，优化器不会枚举它们的组合。
- `shifts.json` — 4 个班次 15 个步骤；每步含 `at`（逻辑秒）、`url`、可选
  `work_orders`（同作用域重登）与 `expect.order`（由生产回放引擎对真值状态
  原生推导的完整 ref 顺序）。
- `scenario.json` — 题面 canonical 常量、验收点与计数。
- `supplement.chosen.json`（根）与 `out/supplement.chosen.json` — 求解器选出的
  最低费用合法补件（费用 11，许可 seq `[1,2,3,4,5]`），每条写入带绑定坐标。
- `out/solution.json` — 选择结果、费用、tie-break 键与枚举统计。
- `out/report.json` — 该补件下全班次逐步回放证据（含 S4 的 4000 成员）。
- `out/legacy-baseline-report.json` — 不装补件的旧工具视角基线（展示取整/排序损失）。
- `out/diagnosis-P-A-EXP.json` — 撤去 A 到期许可后的首个不可核准诊断。
- `out/verify-summary.json` — `verify` 的 15 项检查与结论。

重新生成会覆盖 `handoff/`、`bindings.json`、`permissions.json`、`shifts.json`、
`scenario.json`；`out/` 下的证据由 `solve/replay/verify/diagnose/legacy` 重写。
