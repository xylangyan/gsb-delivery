# 回查回执 · book1_locked_jia

- 工单标题：审批额外锁住甲词的工单：同册不可发布，早先两本原册仍各可查
- 结论状态：**不可发布（授权不足或约束冲突，附失真诊断）**
- 授权改动处数：**0**
- 搜索空间 / 实际候选：6 / 6，最优代价 None
- 说明：No authorized plan reaches every required expanded name; receipt is diagnostic only.

## 实际变更（每处可核）
无授权改动。

## 两个/多个实际读口的展开名
### 读口 `volume`（volume，文件 `partial/best_effort.volume.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| jia | #0 | `Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| yi | #1 | `Oak` | `{urn:part}Oak` | `Oak` | ❌ 失真 |

## 共用卡片字节
- `codes_item` → `partial/best_effort.codes_item.shared.xml`，sha256 `142e637c0f3b45bc…`，26 字节，被 volume 共用；卡内改动 0 处只计一次。

## 早先分开交付的原册（仍各可查）
- `source_jia` `site-a-codebook/code[0]` `Oak` → `{urn:part}Oak`（来源 甲站点早先分开交付的两本之一）✅
- `source_yi` `site-b-codebook/code[0]` `Oak` → `Oak`（来源 乙站点早先分开交付的两本之一（实际无命名空间））✅

## 失真诊断（不可发布原因）
- [qname_code] `yi` @ `volume` root/v:codes：期望 `Oak`，实际读到 `{urn:part}Oak`。
- 授权缺口 `token_word_locked`：乙 word at root/v:codes[1] is not in the authorized mutable token set []
- 授权缺口 `need_empty_default`：bare QName must have no namespace but resolves to 'urn:part'; an authorized xmlns="" declaration is required at the code item or a covering card/element site
- 结构冲突：multiple unprefixed QName tokens in one code element share the in-scope default namespace; locked words cannot expand to different namespaces unless an authorized declaration/rewrite exists

## 产物清单
- `doc:volume` → `partial/best_effort.volume.fixed.xml`
- `artifact:codes_item` → `partial/best_effort.codes_item.shared.xml`
