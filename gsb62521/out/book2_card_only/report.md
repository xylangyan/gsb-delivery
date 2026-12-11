# 回查回执 · book2_card_only

- 工单标题：只给卡级声明权限的工单：应报不可发布并定位失真代码
- 结论状态：**不可发布（授权不足或约束冲突，附失真诊断）**
- 授权改动处数：**1**
- 搜索空间 / 实际候选：3 / 3，最优代价 None
- 说明：No authorized plan reaches every required expanded name; receipt is diagnostic only.

## 实际变更（每处可核）

| # | 范围 | 位置 | 改动 | 前 | 后 | 坐标 |
|---|---|---|---|---|---|---|
| 1 | artifact:card | cardbook/e:card@. xmlns | add_namespace_declaration | `` | `xmlns="urn:part"` | L2:10 |

## 两个/多个实际读口的展开名
### 读口 `volume`（volume，文件 `partial/best_effort.volume.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| jia | #0 | `Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| yi | #1 | `Oak` | `{urn:part}Oak` | `Oak` | ❌ 失真 |
| 标签 check | element | `<check>` | `{urn:part}check` | `{urn:part}check` | ✅ |

### 读口 `cc`（shell，文件 `partial/best_effort.cc.fixed.xml`）

| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |
|---|---|---|---|---|---|
| jia | #0 | `Oak` | `{urn:part}Oak` | `{urn:part}Oak` | ✅ |
| yi | #1 | `Oak` | `{urn:part}Oak` | `Oak` | ❌ 失真 |
| 标签 check | element | `<check>` | `{urn:part}check` | `{urn:part}check` | ✅ |

## 共用卡片字节
- `card` → `partial/best_effort.card.shared.xml`，sha256 `715d7f7cc72dfda3…`，83 字节，被 volume, cc 共用；卡内改动 1 处只计一次。

## 失真诊断（不可发布原因）
- [qname_code] `yi` @ `volume` cardbook/e:card/e:v：期望 `Oak`，实际读到 `{urn:part}Oak`。
- [qname_code] `yi` @ `cc` ccshell/e:card/e:v：期望 `Oak`，实际读到 `{urn:part}Oak`。
- 授权缺口 `token_word_locked`：乙 word at cardbook/e:card/e:v[1] is not in the authorized mutable token set []
- 授权缺口 `need_empty_default`：bare QName must have no namespace but resolves to 'urn:part'; an authorized xmlns="" declaration is required at the code item or a covering card/element site
- 授权缺口 `token_word_locked`：乙 word at ccshell/e:card/e:v[1] is not in the authorized mutable token set []
- 授权缺口 `need_empty_default`：bare QName must have no namespace but resolves to 'urn:part'; an authorized xmlns="" declaration is required at the code item or a covering card/element site
- 结构冲突：multiple unprefixed QName tokens in one code element share the in-scope default namespace; locked words cannot expand to different namespaces unless an authorized declaration/rewrite exists

## 产物清单
- `doc:volume` → `partial/best_effort.volume.fixed.xml`
- `doc:cc` → `partial/best_effort.cc.fixed.xml`
- `artifact:card` → `partial/best_effort.card.shared.xml`
