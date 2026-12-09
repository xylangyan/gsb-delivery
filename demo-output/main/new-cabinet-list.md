# 新柜（收 ISBN-13：978 与 979）（CAB-NEW）

- 名单编号：`LIST-CAB-NEW`
- 版本：`CAB-NEW@30260b071d29`（revision 5）
- 生成时间：2026-12-10T08:00:00Z
- 内容 SHA-256：`30260b071d297ea1613579a9a4b6ce972986c1bb06875d9d674429a6b0c0cf02`
- 凭据：`CRED-CAB-NEW-30260b071d` HMAC-SHA256 `b5764616a3f8f153b133d6fc…`

## 状态计数

| 状态 | 条数 |
| --- | ---: |
| `invalid_isbn` | 0 |
| `cabinet_format_rejected` | 0 |
| `missing_evidence` | 0 |
| `edition_conflict` | 1 |
| `ready` | 2 |

## 条目

| 登记号 | 原始号码 | 世代 | 书版 | 签发源 | 格式 | 证据 | 状态 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R-QW-NEW | `978-7-111-40000-4` | ISBN13-978 | ED-QW-STD | SRC-QW | 合法 | 充分 | `ready` | 冲突书版=ED-QW-STD |
| R-TRAP-NEW | `978-1-85798-218-3` | ISBN13-978 | ED-YI | SRC-B | 合法 | 充分 | `edition_conflict` | 冲突书版=ED-JIA,ED-YI |
| R-979 | `9791234567896` | ISBN13-979 | ED-979-ONLY | SRC-979 | 合法 | 充分 | `ready` | 冲突书版=ED-979-ONLY |
