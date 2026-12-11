# 回查回执 · demo-six-cards-two-shells

- 工单标题：泛化演示：6 张卡 + 两张抄送外壳
- 结论状态：**可发布（已达全部展开名要求，改动最少）**
- 授权改动处数：**9**（工单预期最少 9 处）
- 搜索空间 / 实际候选：32 / 32，最优代价 9

## 实际变更（每处可核）

| # | 范围 | 位置 | 改动 | 前 | 后 | 坐标 |
|---|---|---|---|---|---|---|
| 1 | document:volume | book xmlns:q | add_namespace_declaration | `` | `xmlns:q="urn:part"` | L1:42 |
| 2 | document:volume | book xmlns:r | add_namespace_declaration | `` | `xmlns:r="urn:part"` | L1:42 |
| 3 | document:volume | book xmlns:u | add_namespace_declaration | `` | `xmlns:u="urn:part"` | L1:42 |
| 4 | document:volume | book/card[@id='F']/code | rewrite_qname_token | `Oak` | `q:Oak` | L3:11 |
| 5 | document:volume | book/card[@id='G']/code | rewrite_qname_token | `Oak` | `r:Oak` | L7:11 |
| 6 | artifact:CARD_H | book/card[@id='H']/code#H | rewrite_qname_token | `Oak` | `q:Oak` | L11:11 |
| 7 | document:volume | book/card[@id='I']/code | rewrite_qname_token | `Oak` | `r:Oak` | L15:11 |
| 8 | document:volume | book/card[@id='J']/code | rewrite_qname_token | `Oak` | `u:Oak` | L19:11 |
| 9 | document:volume | book/card[@id='K']/code | rewrite_qname_token | `Oak` | `u:Oak` | L23:11 |

## 两个/多个实际读口的展开名
### 读口 `volume`（volume，文件 `volume.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| F | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| G | #0 | `r:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| H | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| I | #0 | `r:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| J | #0 | `u:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| K | #0 | `u:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |

### 读口 `cc1`（shell，文件 `cc1.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| H | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |

### 读口 `cc2`（shell，文件 `cc2.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| H | #0 | `q:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |

## 共用卡片字节
- `CARD_H` → `card_H.shared.xml`，sha256 `0ae449161fc689cb…`，81 字节，被 volume, cc1, cc2 共用；卡内改动 1 处只计一次。

## 产物清单
- `doc:volume` → `volume.fixed.xml`
- `doc:cc1` → `cc1.fixed.xml`
- `doc:cc2` → `cc2.fixed.xml`
- `artifact:CARD_H` → `card_H.shared.xml`
