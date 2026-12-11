# 回查回执 · book3_extra_no_prefix

- 工单标题：某卡无合法前缀：部分回执不得冒充完整成品
- 结论状态：**部分回执（存在无合法前缀的卡，不得冒充完整成品）**
- 授权改动处数：**6**（工单预期最少 6 处）
- 搜索空间 / 实际候选：8 / 8，最优代价 6
- 说明：Some cards have no legal approved prefix; this is a queryable partial receipt, not a complete finished volume.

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
### 读口 `volume`（volume，文件 `partial/best_effort.volume.partial.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| A | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| B | #0 | `r:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| C | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| D | #0 | `r:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| E | #0 | `Oak` | `{urn:deck}Oak` | `{urn:part}Oak` | ❌ 失真 |

### 读口 `cc_q`（shell，文件 `partial/best_effort.cc.partial.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| C | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |

## 共用卡片字节
- `C` → `partial/best_effort.card_C.shared.partial.xml`，sha256 `3aa02486155fae89…`，102 字节，被 volume, cc_q 共用；卡内改动 1 处只计一次。

## 失真诊断（不可发布原因）
- [qname_code] `E` @ `volume` book/card[@id='E']/code：期望 `{urn:part}Oak`，实际读到 `{urn:deck}Oak`。
- 无合法前缀卡 `E`（批准表 []）：no approved prefix resolves to the required expanded name in every reading port; card-internal declarations are locked

## 产物清单
- `doc:volume` → `partial/best_effort.volume.partial.xml`
- `doc:cc_q` → `partial/best_effort.cc.partial.xml`
- `artifact:C` → `partial/best_effort.card_C.shared.partial.xml`
