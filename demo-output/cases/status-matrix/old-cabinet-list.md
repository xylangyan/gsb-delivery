# 旧柜（只收 ISBN-10）（CAB-OLD）

- 名单编号：`LIST-CAB-OLD`
- 版本：`CAB-OLD@01d8349b8736`（revision 7）
- 生成时间：2026-12-10T08:00:00Z
- 内容 SHA-256：`01d8349b8736162d94c95805379bd730edf1b83f70f77026be3cafafee12c0ae`
- 凭据：`CRED-CAB-OLD-01d8349b87` HMAC-SHA256 `820c9dace7e084f0149d682e…`

## 状态计数

| 状态 | 条数 |
| --- | ---: |
| `invalid_isbn` | 0 |
| `cabinet_format_rejected` | 1 |
| `missing_evidence` | 1 |
| `edition_conflict` | 1 |
| `ready` | 1 |

## 条目

| 登记号 | 原始号码 | 世代 | 书版 | 签发源 | 格式 | 证据 | 状态 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R-ST-NOEV | `0-306-40615-2` | ISBN10 | ED-ST-NOEV | SRC-ST4 | 合法 | 不足 | `missing_evidence` | 冲突书版=ED-ST-NOEV |
| R-ST-OKOLD | `7-111-40000-3` | ISBN10 | ED-ST-OK | SRC-ST1 | 合法 | 充分 | `ready` | 冲突书版=ED-ST-OK |
| R-ST-WRONGCAB | `978-7-111-40000-4` | ISBN13-978 | ED-ST-OK | SRC-ST1 | 合法 | 充分 | `cabinet_format_rejected` | 冲突书版=ED-ST-OK；本柜不收该世代 |
| R-ST-CA | `1-85798-218-5` | ISBN10 | ED-ST-CA | SRC-STA | 合法 | 充分 | `edition_conflict` | 冲突书版=ED-ST-CA,ED-ST-CB |
