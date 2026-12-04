# 盘后双柜交割对账小样

同一批 FIX ExecutionReport 成交回报，一份 SOH 交割报文同时交给交易台与清算台离线对账。

## 两台的 pyfixmsg 读法（同一份字节副本）

| 接收台 | 现成 Codec | 解码口径 |
| --- | --- | --- |
| 交易台 | `Codec(decode_as='UTF-8')` | 普通字段按 UTF-8；Encoded*（355 等）按报文里的 347 |
| 清算台 | `Codec(decode_all_as_347=True)` | 整个报文都按报文里的 347 |
| 原对照 | `Codec()` | 默认 UTF-8，Encoded* 同样按 347 |

同批只允许一个 347，候选 `UTF-8` / `latin-1`。355（EncodedText）栏位本小样只接受一个字节。

## 编码事实（é = U+00E9）

- UTF-8 下 é = `C3 A9` 两字节；latin-1 下 é = `E9` 一字节。
- 阶段一：E1 的备注签在 58，只准 UTF-8，两柜在 `347=UTF-8` 下都读 `é`；
  E2 的备注签在 355，只接受单字节，单独 `347=latin-1` 时两柜都读 `é`。
- 合批无解，`solve_batch` 给出具体定位：
  - 347=UTF-8：订单 **B / E2** 在**两台**都失真——正规 UTF-8 需 2 字节塞不进单字节 355；
    改塞 latin-1 单字节 `E9` 后，两台按 UTF-8 真实试读均 `UnicodeDecodeError`。
  - 347=latin-1：订单 **A / E1** 在**清算台**失真（UTF-8 双字节被读成 mojibake `Ã©`）；
    若 58 改放 latin-1 单字节，**交易台** UTF-8 立即解码失败。
- 审批 `APPR-001` 后只改 TPL-A 一个模板（58 → 355，TPL-B 不动），全批
  `347=latin-1`，E1/E2 的 355 各占 1 字节 `E9`，两台均读回 `é`。

## 身份回执与防错配

- 37 OrderID、17 ExecID、150 ExecType、39 OrdStatus 由两台各自从真实字节回读并核对。
- `attach_receipts` 只按 `(OrderID, ExecID)` 挂回原订单；同为 `é` 备注的成交 E1
  （150=F）与撤单 E3（150=4）不会互相错配。
- E3 与 E1 共用 TPL-A，另有单独审批（`APPR-002`）保留在 58 的独立清算备注
  `SETTLE-OK`；模板改动只动人类备注位置，两条备注各居 58 / 355，
  若被挤进同一位置 `serialise_soh` 直接拒绝。

## 字节口径

- 354、9、10 全部按实际写出字节盖章：354=355 实际字节数；9=35 起到 10 前的字节数；
  10=前缀字节和 mod 256 的三位补零。
- `audit_wire_bytes` 从最终报文独立反算复核，并与 pyfixmsg 自带
  `len_and_chsum`（喂原始字节，不经 unicode 重编码）交叉核对。
- 已签空字段（`30=`）原样保留；每条报文 347 恰好出现一次。
- 清算柜每批 355 字节总限额默认 8（`CLEARING_355_BATCH_QUOTA_BYTES`），
  `deliver_batch(..., quota_bytes=...)` 可覆盖，超额即拒绝交割。

## 运行

```bash
.venv/bin/python -m pytest recon/test_settlement.py -v   # 11 项验收
.venv/bin/python -m recon.run_demo                       # 端到端演示，落盘 settlement_batch.soh
```

`settlement_batch.soh` 为两柜共用的 SOH 真实副本（latin-1，3 条回报，355 合计 3 字节）。
