# GSB1109-PERSONAL-59972 最小字节改写

## 选定审批分支

- 运营端要原旧值：保留第 1 行 `ROOT-ROUTE-W01` 的旧 `route`。
- 按物理先后隐去后项 `ROOT-ROUTE-W02`，即原 `incoming.hjson:9` 的新 `route`。
- 改写方式只清空该完整字段的 26 个内容字节，保留该行 LF 作为原行空位；文件从 338 字节变为 312 字节，净减 26 字节。
- 其余行逐字节不变；第 4–8 行已签子对象的行号、值和 SHA-256 摘要不变。
- 文档使用 Hjson 换行分隔，不依赖逗号或其他分隔符，因此不需要修改未批准分隔符。

## 交付 Hjson

文件：`redacted.hjson`

```hjson
route: old-route-gsb-59972
note: 中转说明：正文含 # 井号，# 后的后缀必须原样读回
# 真正注释：下一行开始为已签子对象
signed: {
  writer: dispatch-ops
  signed_at: 2026-12-04T09:00:00+08:00
  seal: SIGNED-GSB1109-PERSONAL-59972
}

receiver: new-receiver-config
region: cn-east
```

第 9 行为保留的空行，对应原写入号 `ROOT-ROUTE-W02` 的原物理位置。

## 原生 dict 结果

使用 `hjson.loads(text, object_pairs_hook=dict)`：

```json
{
  "route": "old-route-gsb-59972",
  "note": "中转说明：正文含 # 井号，# 后的后缀必须原样读回",
  "signed": {
    "writer": "dispatch-ops",
    "signed_at": "2026-12-04T09:00:00+08:00",
    "seal": "SIGNED-GSB1109-PERSONAL-59972"
  },
  "receiver": "new-receiver-config",
  "region": "cn-east"
}
```

## pairs 结果

使用 `hjson.loads(text, object_pairs_hook=list)`：

```python
[
    ("route", "old-route-gsb-59972"),
    ("note", "中转说明：正文含 # 井号，# 后的后缀必须原样读回"),
    ("signed", [
        ("writer", "dispatch-ops"),
        ("signed_at", "2026-12-04T09:00:00+08:00"),
        ("seal", "SIGNED-GSB1109-PERSONAL-59972"),
    ]),
    ("receiver", "new-receiver-config"),
    ("region", "cn-east"),
]
```

原始来件的 pairs 中，同一根节仍有两次 route 原写入：

```python
[
    ("route", "old-route-gsb-59972"),  # ROOT-ROUTE-W01, incoming.hjson:1, bytes [0, 26)
    # ...
    ("route", "new-route-gsb-59972"),  # ROOT-ROUTE-W02, incoming.hjson:9, bytes [265, 291)
]
```

原始原生 dict 按最后同名键取值，结果为 `route = "new-route-gsb-59972"`；交付件原生 dict 已变为旧值。

## 井号说明的真实读回

未加引号的 `note` 值由 Hjson 扫描到行尾，行内 `#` 是值正文，不是注释起点。真实读回值为：

```text
中转说明：正文含 # 井号，# 后的后缀必须原样读回
```

若错误执行“见 `#` 即注释”，会裁成 `中转说明：正文含`；校验脚本将该错误裁剪值作为反例并断言未发生。

## 不同子对象内的同名 route

补充样件：`nested_incoming.hjson` 与 `nested_redacted.hjson`。批准范围仅为 `inbound_hub` 子对象，删除 `nested_redacted.hjson:3` 的完整字段行内容 22 字节并保留空行；`outbound_hub` 内的同名 route 位于 `nested_redacted.hjson:7`，原样保留。

交付后的原生 dict：

```json
{
  "inbound_hub": {
    "desk": "intake-01"
  },
  "outbound_hub": {
    "route": "hub-new-beta",
    "desk": "dispatch-02"
  }
}
```

交付后的 pairs：

```python
[
    ("inbound_hub", [
        ("desk", "intake-01"),
    ]),
    ("outbound_hub", [
        ("route", "hub-new-beta"),
        ("desk", "dispatch-02"),
    ]),
]
```

## 未批准分隔符与失败读口

本次条件未触发：删除唯一目标行后，交付件直接通过仓库自带 Hjson 解码器和 `hjson.tool -j` 读回。台账中记录：

```json
{
  "separator_edit_required_after_target_line_deletion": false,
  "original_unapproved_separator_character": null,
  "failing_read_port": null,
  "parser_error": null
}
```

复跑校验：

```bash
./.venv/bin/python gsb-59972/verify.py
./.venv/bin/python -m hjson.tool -j gsb-59972/redacted.hjson
```

机器可读结果位于 `main_native_dict.json`、`main_pairs.json`、`incoming_pairs.json`、`nested_results.json` 和 `audit_ledger.json`。
