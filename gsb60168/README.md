# GSB1109-PERSONAL-60168 · 扫描贴标候选裁定

用仓库自带的 `usaddress`（`parse` / `tag`）对合成扫描贴标工单做候选清理裁定。
每份工单给出 **UTF-8 原字节文件**、**允许删除的原字节区间（半开 `[start, end)`，偏移从 0 开始）**、
**费用（分）** 和 **经人确认的真实字段字样及其必须来自的原区间**；候选名单在清单中有限枚举，
引擎只裁定这些候选，不产生清单外的清理方案。

## 场景与结论

| 工单 | 合成要素 | 候选 | 裁定 |
| --- | --- | --- | --- |
| `WO-60168-01` | 扫描号 `SCAN-N7-4412` 含 N（`[82,83)`）；地址两个独立 N：行首方向 N1 `[90,91)`、第二条街尾部 N2 `[107,108)`；同形街名 `MAIN` 于交叉口前后各一次 `[92,96)` / `[102,106)`；交叉口行在纸条下半（第 5/5 行，字节 85%） | `C01-KEEP-DIR`（只删扫描号 N，保留 N1 作第一条街方向） | `CONFIRMED_BOOKABLE` |
| `WO-60168-01` | 同上 | `C01-DEL-STRAY`（按普通校对单删 N1） | `REJECTED_FIELD_PROVENANCE`（确认的 `StreetNamePreDirectional=N@[90,91)` 无法重建） |
| `WO-60168-02` | 与 01 完全相同的地址显示 `N MAIN ST & MAIN N ST UNIT 5B`，同样的 N/MAIN 布局；但地址行在纸条上半（第 1/7 行，MAIN2 字节 14%），尾部为长页脚 | `C02-KEEP-DIR` | `NOT_CONFIRMED_EVIDENCE`（字段对账与“方向来自第一条街”均通过，唯“交叉口后字段在纸条下半”失败） |
| `WO-60168-02` | 同上 | `C02-DEL-STRAY` | `REJECTED_FIELD_PROVENANCE` |
| `WO-60168-03` | `OAK-LAND AVE`；授权删除连字符 `[3,4)` 后 `OAK[0,3)` + `LAND[4,8)` 拼成新词 `OAKLAND` | `C03-MERGE` | `BOOKABLE`（`StreetName=OAKLAND` 的来源精确为两段，原字节 `4F 41 4B` / `4C 41 4E 44` 分段留存） |
| `WO-60168-04` | `… 授权区间边界测试 加急件`；授权区间 `[42,43)` 切进 `加`（U+52A0，字节 `[42,45)` = `E5 8A A0`）的首字节 | `C04-CUT` | `BLOCKED_HALF_CHAR_BOUNDARY`（报告原偏移 **43**；不应用删除；原字节哈希不变） |

关键辨析：

- **同显示、同费、异来源**：`C01-KEEP-DIR` 与 `C02-KEEP-DIR` 的地址显示与 `usaddress`
  标签序列完全相同，两笔扫描号删除 `G01-SCAN-N` / `G02-SCAN-N` 原费均为 200 分；
  但来源 SHA-256 与区间不同，且只有 `WO-60168-01` 同时满足两条源证据规则，故唯一确认
  `C01-KEEP-DIR @ WO-60168-01`。`WO-60168-02` 是“另一个同费来源”，但不能支持确认。
- **费用互换**：`SWAP-TWINS` 交换 `G01-SCAN-N`↔`G02-SCAN-N`（同费 200，记录交换、数值不变）；
  `SWAP-CROSS` 交换 `G01-SCAN-N`↔`G03-MERGE`（200↔150）。费用只进台账分组，不参与裁定。
- **NBSP 验证**：把两个被互换输出中的 ASCII 空格替换为 U+00A0（UTF-8 `C2 A0`）后，
  `usaddress.parse` 的标签序列与普通空格完全一致（tokenizer 的 Unicode `\s` 视 NBSP 为空白）；
  字节级来源映射仍按原区间区分，NBSP 仅为验证视图，不回写原始数据。
- **半字符守卫**：任何删除端点不在 UTF-8 字符边界上时，引擎报告原偏移、所在字符及完整字节区间，
  候选拦截；`gsb60168/data/raw/*.bin` 全程只读，测试校验前后 SHA-256 一致。

## 目录

- `gsb60168/fixtures.py` — 确定性构造器，生成 `data/work_orders.json` 与 `data/raw/*.bin`。
- `gsb60168/engine.py` — 字节区间校验/删除、字符→原字节来源映射、`usaddress` parse/tag 对齐、
  确认字段对账、两条源证据规则、费用分组与互换、NBSP 探针、报告数据装配。
- `gsb60168/report.py` — 中文 Markdown 报告渲染。
- `gsb60168/cli.py` — 入口，写出 `out/adjudication_report.json` 与 `out/adjudication_report.md`。
- `tests/test_gsb60168.py` — 15 个 unittest 用例（含 6 个 subTest 子断言），覆盖上述全部不变量。
- `gsb60168/data/` — 冻结输入清单与原始字节；`gsb60168/out/` — 生成的裁定结果。

## 复现

```bash
.venv/bin/python -m gsb60168.fixtures          # 重建 data/（确定性）
.venv/bin/python -m gsb60168.cli               # 运行裁定并写 out/
.venv/bin/python -m pytest tests/test_gsb60168.py -v
```

也可直接阅读 `gsb60168/out/adjudication_report.md` 获取逐 token 标签、逐字段来源、
规则证据、费用矩阵、NBSP 对比与半字符告警。
