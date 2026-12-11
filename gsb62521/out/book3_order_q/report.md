# 回查回执 · book3_order_q

- 工单标题：首单（q 属 urn:part）：最少 6 处改动
- 结论状态：**可发布（已达全部展开名要求，改动最少）**
- 授权改动处数：**6**（工单预期最少 6 处）
- 搜索空间 / 实际候选：8 / 8，最优代价 6

## 实际变更（每处可核）

| # | 范围 | 位置 | 改动 | 前 | 后 | 坐标 |
|---|---|---|---|---|---|---|
| 1 | document:volume | book xmlns:q | add_namespace_declaration | `` | `xmlns:q="urn:part"` | L1:42 |
| 2 | document:volume | book xmlns:r | add_namespace_declaration | `` | `xmlns:r="urn:part"` | L1:42 |
| 3 | document:volume | book/card[@id='A']/code | rewrite_qname_token | `Oak` | `q:Oak` | L3:11 |
| 4 | document:volume | book/card[@id='B']/code | rewrite_qname_token | `Oak` | `r:Oak` | L7:11 |
| 5 | artifact:C | book/card[@id='C']/code#C | rewrite_qname_token | `Oak` | `q:Oak` | L11:11 |
| 6 | document:volume | book/card[@id='D']/code | rewrite_qname_token | `Oak` | `r:Oak` | L15:11 |

## 两个/多个实际读口的展开名
### 读口 `volume`（volume，文件 `volume.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| A | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| B | #0 | `r:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| C | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| D | #0 | `r:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |

### 读口 `cc_q`（shell，文件 `cc.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| C | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |

## 共用卡片字节
- `C` → `card_C.shared.xml`，sha256 `3aa02486155fae89…`，102 字节，被 volume, cc_q 共用；卡内改动 1 处只计一次。

## 产物清单
- `doc:volume` → `volume.fixed.xml`
- `doc:cc_q` → `cc.fixed.xml`
- `artifact:C` → `card_C.shared.xml`
