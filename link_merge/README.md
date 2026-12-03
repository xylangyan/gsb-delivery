# link_merge — 合卷引用式链接规划器

冻结的 `html2text` 包不改动。本目录只在转换**之前**模拟它的引用式链接记账规则
（`previousIndex` / `acount` / `self.a` 的段末与文末刷新），从签单允许的 href
写法里选出**实际编辑费最小的共用 HTML**，再用真正的转换器复核成品；成品编号一律
由转换器原生产生，不手补任何编号。

## 文件

- `merge_planner.py` — 模拟 + 搜索（记忆化复用段首的编号/活动说明状态）。
- `repro.py` — 题面 A/B/C 范例的七条原生复现。
- `run_cases.py` — 六个签收情景，均经真实转换器原生校验。
- `property_test.py` — 300 组随机实例，与“穷举每种写法 × 真转换器”的最优解比对。

## 模型

- `Variant(href, cost, approval_index)`：签单允许的一种 href 写法、改值成本、
  原位置上的批准序。
- `Link(...)`：原定位（`fragment`/`position`）、可见字、固定 `title`、
  `original_target`（原 href 经合卷基址 `urljoin` 的读取地址），以及可空的签收
  约束 `forced_number` / `forced_emit_label` / `forced_footnote_ordinal`。
- `Flush(label, position)`：在 `links_each_paragraph=True` 时确实会发出活动
  说明的普通正文段落边界。
- `Constraint(max_footnote_count=...)`：允许的总说明条数。

候选是否成立只看 `urljoin(基址, href) == 原目标`；URL 外形相似不算接件事实。

## 转换配置（接件台给）

参考式链接 `inline_links=False`；最初小样 `use_automatic_links=False`、
`wrap_links=False`、`bodywidth=0`；是否每段发说明由 `links_each_paragraph` 决定。

## 交付字段（每个原链接）

`run_cases.py` 对每条链接打印：原定位与原 href、最终采用的共用 href 及费用、
最终编号、脚注读取地址（= 原目标）、真正说明位置（段标签或文末）与说明序号。

## 守不住时的失败类别

- `original-target-unholdable`：没有任何允许写法能 `urljoin` 回原目标。
- `number-allocation`：可用写法的去重/分配结果给不出签收的实际编号。
- `footnote-emission`：提前发说明的配置下，说明实际发出位置/序号与签收不符
  （含“已发出的同 href+title 不能回叫旧号”）。
- `footnote-cap`：实际说明条数超过允许总数。
