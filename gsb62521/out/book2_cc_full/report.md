# 回查回执 · book2_cc_full

- 工单标题：抄送完整授权工单：卡级默认声明 + 编码项默认与 g 声明 + 甲词；册根与外壳锁定
- 结论状态：**可发布（已达全部展开名要求，改动最少）**
- 授权改动处数：**4**（工单预期最少 4 处）
- 搜索空间 / 实际候选：24 / 24，最优代价 4

## 实际变更（每处可核）

| # | 范围 | 位置 | 改动 | 前 | 后 | 坐标 |
|---|---|---|---|---|---|---|
| 1 | artifact:card | cardbook/e:card@. xmlns | add_namespace_declaration | `` | `xmlns="urn:part"` | L2:10 |
| 2 | artifact:card | cardbook/e:card@e:v xmlns | add_namespace_declaration | `` | `xmlns=""` | L3:9 |
| 3 | artifact:card | cardbook/e:card@e:v xmlns:g | add_namespace_declaration | `` | `xmlns:g="urn:part"` | L3:9 |
| 4 | artifact:card | cardbook/e:card/e:v#0 (甲) | rewrite_qname_token | `Oak` | `g:Oak` | L3:10 |

## 两个/多个实际读口的展开名
### 读口 `volume`（volume，文件 `volume.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| jia | #0 | `g:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| yi | #1 | `Oak` | `Oak` | `Oak` | ✅ |
| 标签 check | element | `<check>` | `{urn:part}check` | `{urn:part}check` | ✅ |

### 读口 `cc`（shell，文件 `cc.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| jia | #0 | `g:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| yi | #1 | `Oak` | `Oak` | `Oak` | ✅ |
| 标签 check | element | `<check>` | `{urn:part}check` | `{urn:part}check` | ✅ |

## 共用卡片字节
- `card` → `card.shared.xml`，sha256 `d866720823377ad0…`，113 字节，被 volume, cc 共用；卡内改动 4 处只计一次。

## 产物清单
- `doc:volume` → `volume.fixed.xml`
- `doc:cc` → `cc.fixed.xml`
- `artifact:card` → `card.shared.xml`
