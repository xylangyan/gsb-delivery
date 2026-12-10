# OpenStruct YAML 旧卷原字段核对台账

配套可执行核对: `test/ostruct/test_yaml_legacy_forensics.rb`（13 项，随 `rake test` 一起跑）。
库代码不改动；下列结论均可由该测试与 `lib/ostruct.rb` 复现。

## 两种已知写口

- 现行写口 `OpenStruct#encode_with`（lib/ostruct.rb:449）：逐字段把符号键转字符串写给 coder；
  当且仅当真实字段只有 `:table` 一个时，自动补写 `legacy_support!: true` 假条目（lib/ostruct.rb:453）。
- 旧包裹写口：只发一个 `table` 键，全部真实字段作为它的值（历史格式，见 `test_legacy_yaml`，test/ostruct/test_ostruct.rb:392）。
  `init_with`（lib/ostruct.rb:462）见到恰好一个键且名为 `table` 时解包，把内层哈希当真实字段。

## 两个核对位置

- 外部位置（交给 coder 的普通映射）：字符串键，只含文本/数值/普通容器。
  取证方法：把文档 tag 换成 `!!map` 后按普通映射解析，完全不经 `init_with`。
- 内部位置（`init_with` 之后）：`send(:table!)` 取真实 `@table`，符号键。
  符号键可读、可对照，但不单独证明该业务字段曾被填写——同一内部形态可能来自不同原行。

## 模糊卷的两种原行

coder 映射为 `table => {:count=>4}` 且带 `legacy_support! => true` 的卷，字节完全相同地可由两条原行产生：

1. 单字段原行 `OpenStruct.new(table: {count: 4})`——`legacy_support!` 是自动补写的假条目；
2. 双字段原行 `OpenStruct.new(table: {count: 4}, :legacy_support! => true)`——布尔字段真实存在。

二者 dump 结果同为：

```yaml
--- !ruby/object:OpenStruct
table:
  :count: 4
legacy_support!: true
```

反例（不模糊）：`legacy_support!: false`、不含 `:table` 的单字段、以及三键及以上的文档。

## 卷条 A、B 的核对结论

- 两条外部 coder 映射同形，均确由现行 `encode_with` 写出，各自在证据齐备前都是上述两可。
- 联合签表示 A、B 共三个实际字段：只可能是 1+2，恰好一条真正填过第二字段；卷上字节无法指认是哪条。
- A 回单齐备（证明双字段）：保留布尔字段，真实字段为 `{table: {count: 4}, legacy_support!: true}`，
  经现行 `encode_with` 发行，普通 `init_with` 旧台回读逐字段保真。
- B 重开为仅有 `table`：真实字段为 `{table: {count: 4}}`，经已声明的旧包裹写口发行，
  原 `table` 作为包裹内部的一个键（外层 `table` 解包、内层 `:table` 保留）：

```yaml
--- !ruby/object:OpenStruct
table:
  :table:
    :count: 4
```

- 单键 `table` 旧卷（内裹 `count`）重开后真实字段为 `{count: 4}`；再经旧包裹写口发行可重现原卷，
  经现行写口发行则变为扁平的 `count: 4`。

## 留待与更新规则

- 证据未定的卷条不发行到仍用普通 `init_with` 的旧台，台账同时保留可复现旧 coder 内容的两种原行。
- 汇总单里同一卷条可重复出现：确认次数按真实原条号逐次回查，不按汇总单上的出现次数合并。
- 补充的真实字段证明（如长档重叠班签）只更新与它共用原条号的条目，其他原条号维持原核对状态。
