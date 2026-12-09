# 新柜（收 ISBN-13：978 与 979）（CAB-NEW）

- 名单编号：`LIST-CAB-NEW`
- 版本：`CAB-NEW@1b81971c6b13`（revision 7）
- 生成时间：2026-12-10T08:00:00Z
- 内容 SHA-256：`1b81971c6b130f68f8127e16ad9cc9c314d6db842af0893dfa4c14e9a8bb0231`
- 凭据：`CRED-CAB-NEW-1b81971c6b` HMAC-SHA256 `035bd737d21033bcf96f4134…`

## 状态计数

| 状态 | 条数 |
| --- | ---: |
| `invalid_isbn` | 1 |
| `cabinet_format_rejected` | 0 |
| `missing_evidence` | 0 |
| `edition_conflict` | 1 |
| `ready` | 1 |

## 条目

| 登记号 | 原始号码 | 世代 | 书版 | 签发源 | 格式 | 证据 | 状态 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R-ST-BAD | `9781857982184` | - | ED-ST-BAD | SRC-ST3 | 非法(invalid_checksum) | 不足 | `invalid_isbn` | 号码格式非法（校验未通过） |
| R-ST-OK979 | `9791234567896` | ISBN13-979 | ED-ST-979 | SRC-ST2 | 合法 | 充分 | `ready` | 冲突书版=ED-ST-979 |
| R-ST-CB | `978-1-85798-218-3` | ISBN13-978 | ED-ST-CB | SRC-STB | 合法 | 充分 | `edition_conflict` | 冲突书版=ED-ST-CA,ED-ST-CB |
