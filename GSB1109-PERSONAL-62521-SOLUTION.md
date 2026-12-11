# GSB1109-PERSONAL-62521 交付说明

题面三册 QName 合并/命名空间修复任务的完整可执行方案位于 [`gsb62521/`](gsb62521/README.md)，
通用求解包位于 [`qnamerepair/`](qnamerepair/__init__.py)。

**结果（全部由 lxml 回读验证，65/65 验收检查通过，48 个测试通过）**

- 首册合并：合规成品最少 **3** 处改动；锁住甲词的工单正确判为 `unpublishable`，甲/乙两本原册仍可查。
- 第二册固定抄送：共享卡片方案最少 **4** 处卡内改动（两份出件字节相同、只计一次）；仅卡级声明权限的工单判 `unpublishable` 并定位乙代码失真。
- 四卡 A–D 前缀批准表：q 单最少 **6** 处（A=q,B=r,C=q,D=r；根声明 q/r），s 单最少 **7** 处（A=p,B=p,C=s,D=r；根声明 p/r/s）；C 卡在每单整册与抄送中字节相同，两个读口均读到 `{urn:part}Oak`。
- 泛化能力：40 个随机卡数/批准表/多外壳实例与独立暴力最优解一致；无合法前缀的卡产生 `partial` 回执（`complete=false`），不冒充完整成品；另有 6 卡双外壳持久演示（9 处）。

**复现**

```bash
./gsb62521/run.sh                                  # 验收矩阵 + 泛化演示 + pytest
.venv/bin/python gsb62521/run_all.py               # 60 项独立验收 -> gsb62521/out/VERIFICATION_REPORT.md
.venv/bin/python -m pytest qnamerepair/tests/test_solver.py -o addopts="" -q
```

关键证据入口：`gsb62521/out/VERIFICATION_REPORT.md`、各工单目录下的 `receipt.json`/`report.md`/`changes.diff`、
`gsb62521/README.md` 的逐句要求对照。
