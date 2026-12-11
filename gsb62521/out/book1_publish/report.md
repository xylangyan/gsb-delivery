# 回查回执 · book1_publish

- 工单标题：首册合规发布工单：仅编码项自身声明与甲词可改
- 结论状态：**可发布（已达全部展开名要求，改动最少）**
- 授权改动处数：**3**（工单预期最少 3 处）
- 搜索空间 / 实际候选：12 / 12，最优代价 3

## 实际变更（每处可核）

| # | 范围 | 位置 | 改动 | 前 | 后 | 坐标 |
|---|---|---|---|---|---|---|
| 1 | artifact:codes_item | root/v:codes@. xmlns | add_namespace_declaration | `` | `xmlns=""` | L2:11 |
| 2 | artifact:codes_item | root/v:codes@. xmlns:p | add_namespace_declaration | `` | `xmlns:p="urn:part"` | L2:11 |
| 3 | artifact:codes_item | root/v:codes/.#0 (甲) | rewrite_qname_token | `Oak` | `p:Oak` | L2:12 |

## 两个/多个实际读口的展开名
### 读口 `volume`（volume，文件 `volume.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| jia | #0 | `p:Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| yi | #1 | `Oak` | `Oak` | `Oak` | ✅ |

## 共用卡片字节
- `codes_item` → `codes_item.shared.xml`，sha256 `939a57bc9cf2d240…`，56 字节，被 volume 共用；卡内改动 3 处只计一次。

## 早先分开交付的原册（仍各可查）
- `source_jia` `site-a-codebook/code[0]` `Oak` → `{urn:part}Oak`（来源 甲站点早先分开交付的两本之一）✅
- `source_yi` `site-b-codebook/code[0]` `Oak` → `Oak`（来源 乙站点早先分开交付的两本之一（实际无命名空间））✅

## 产物清单
- `doc:volume` → `volume.fixed.xml`
- `artifact:codes_item` → `codes_item.shared.xml`
