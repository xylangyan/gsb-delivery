# MARC21 磁带勘误（errata）

在**不可重排**的 MARC21（ISO 2709）磁带上落地勘误的字节级工具。磁带目录已按
绝对字节位置签收，副本必须：

- 保持每条记录起止位置固定，签住的字段起点 / 范围终点不得移动；
- 同一勘误号在任何记录、任何字段重复出现时使用同一种批准字样；
- 只改交接单上的子字段，字段原序、指示符、其余内容逐字节保留；
- 目录长度槽、起点槽、正文按 MARC21 真实字节数更新，**绝不写 `0000`，
  也不靠挪动别的记录掩盖问题**。

## 设计要点

- `lib/errata/raw_record.rb`：二进制（ASCII-8BIT）解析与重建。字段按原序逐个
  重写，目录每条 12 字节（tag + 4 位长度 + 5 位偏移），leader 的记录长度与
  base address 同步重算。UTF-8 多字节字样不会干扰字节运算。
- `lib/errata/patch_sheet.rb`：勘误号 → 批准字样，按优先次序排列（单字节在前）。
  校验字样为合法 UTF-8 且不含 MARC 分隔符。
- `lib/errata/patcher.rb`：每个勘误号全局只选一个变体，按交接单顺序枚举组合
  （优先字样先试），第一组满足全部签住约束的组合即确定性胜出；全部失败时
  `NoFeasibleChoice` 汇总每种组合被拒原因（`InfeasibleLayout` / `SlotOverflow`）。
- `lib/errata/job.rb`：用与 `MARC::Reader#each_raw` 相同的入口（读 5 位长度槽
  再取整条原始字节）切卷，记录绝对位置；只重建命中的记录，无关记录原样拼接；
  写完用标准 `MARC::Reader` 和本地目录双重重开校验，并产出审计索引。

## 样本与签收结论

勘误表：`X -> [a, é]`（1 / 2 字节），`Y -> [b, ä]`（1 / 2 字节）。

| 场景 | 选择 | 结果 |
| --- | --- | --- |
| 只核第一条（A/B 卷） | `X=a, Y=ä` | 两值合计 3 字节，签住起点不动 |
| 两条一并签收（A 卷） | `X=é, Y=b` | 大 500 净增 2 字节到含终止符恰好 9999；505 净减 2 字节，范围终点与记录长度不变 |
| 两条一并签收（B 卷） | 无可行组合 | 大 500 原件 9998，加 1 固定 ASCII 后为 9999；编辑后 10000，4 位长度槽溢出，拒绝并退出非零 |

原件三个位置的值字节分别为 1、1、3（样本用 `x`、`x`、`中`），不必是批准字样。

## 复现

```sh
bundle exec ruby bin/build_samples.rb out/samples
bundle exec ruby bin/apply_errata.rb out/samples/tape_a.mrc \
  out/samples/manifest_record1_only.json out/r1.mrc out/r1.audit.json
bundle exec ruby bin/apply_errata.rb out/samples/tape_a.mrc \
  out/samples/manifest_full_a.json out/full.mrc out/full.audit.json
bundle exec ruby bin/apply_errata.rb out/samples/tape_b.mrc \
  out/samples/manifest_full_b.json out/full_b.mrc out/full_b.audit.json # 退出码 1
bundle exec ruby bin/query_audit.rb out/full.audit.json \
  --erratum X --position 141 --field-occurrence 2
bundle exec rspec spec
```

## 确定性与局部归档

批准内容不变时重交，选择与副本字节、审计字节完全一致（见规格
`produces identical choices and copy bytes on repeated hand-offs`，输出附
SHA-256）。归档可对单条记录的本地目录独立重读，无需重编码卷内无关记录。
