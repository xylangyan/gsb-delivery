# GSB1109-PERSONAL-62521 端到端回查报告

检查项 65：通过 65，失败 0。

| 检查 | 内容 | 结果 | 细节 |
|---|---|---|---|
| b1-status | 首册工单状态为 published | ✅ PASS | published |
| b1-count | 首册最少改动 3 处 | ✅ PASS | 3 |
| b1-jia | 首册甲词在日常读口展开为 {urn:part}Oak | ✅ PASS | p:Oak -> urn:part |
| b1-yi | 首册乙词保持裸 Oak 且无命名空间 | ✅ PASS | Oak -> None |
| b1-memo-label | 无前缀 memo 标签属于 urn:part 且正文仍为 Oak | ✅ PASS | tag={urn:part}memo text='Oak' |
| b1-root-locked | 根默认 urn:part 与锁定 v=urn:deck 保持 | ✅ PASS | {None: 'urn:part', 'v': 'urn:deck'} |
| b1-code-element-ns | 编码项元素 v:codes 自身仍属于 urn:deck（局部默认置空不影响 v 前缀） | ✅ PASS | {urn:deck}codes |
| b1-shared-bytes | 编码项成品与册内编码项字节一致 | ✅ PASS |  |
| b1-diff-ledger | 改动对照 diff 台账已生成 | ✅ PASS |  |
| b1lock-status | 锁住甲词的工单报 unpublishable | ✅ PASS | unpublishable |
| b1lock-complete | 失败回执 complete=false | ✅ PASS |  |
| b1lock-diagnosis | 回执能查到乙代码失真为 {urn:part}Oak | ✅ PASS | [{"kind": "qname_code", "target_id": "yi", "document": "volume", "locator": "root/v:codes", "token_index": 1, "lexical": "Oak", "expected_expanded": "Oak", "actual_expanded": "{urn:part}Oak"}] |
| b1lock-sources | 早先分开交付的甲本原册仍读到 {urn:part}Oak | ✅ PASS |  |
| b1lock-sources-yi | 早先分开交付的乙本原册仍读到无命名空间 Oak | ✅ PASS |  |
| b1lock-no-fake-product | 失败工单不在顶层冒充成品 | ✅ PASS |  |
| b2-status | 抄送完整工单 published | ✅ PASS | published |
| b2-count | 共用卡片方案恰好 4 处改动 | ✅ PASS | 4 |
| b2-volume-jia | 第二册 volume 读口甲 -> {urn:part}Oak | ✅ PASS | g:Oak->urn:part |
| b2-volume-yi | 第二册 volume 读口乙 -> 无命名空间 Oak | ✅ PASS | Oak->None |
| b2-cc-jia | 第二册 cc 读口甲 -> {urn:part}Oak | ✅ PASS | g:Oak->urn:part |
| b2-cc-yi | 第二册 cc 读口乙 -> 无命名空间 Oak | ✅ PASS | Oak->None |
| b2-check-volume | 原册 check 标签属于 urn:part 且正文 Oak | ✅ PASS | {"id": "check", "document": "volume", "locator": "cardbook/e:card/check", "expanded_uri": "urn:part", "local": "check", "expected_uri": "urn:part", "expected_local": "check", "ok": true, "text": "Oak", "text_matches": true} |
| b2-check-cc | 抄送件 check 标签在外壳默认 urn:other 下仍属于 urn:part | ✅ PASS | {"id": "check", "document": "cc", "locator": "ccshell/e:card/check", "expanded_uri": "urn:part", "local": "check", "expected_uri": "urn:part", "expected_local": "check", "ok": true, "text": "Oak", "text_matches": true} |
| b2-card-identity | 两份出件共用一份字节相同的卡片（== card.shared.xml） | ✅ PASS | vol=113 cc=113 shared=113 |
| b2-once | 卡内 4 处改动各计一次且同时影响两个读口 | ✅ PASS | 4 artifact changes |
| b2-root-locked | 原册根声明锁定（默认/g=urn:part, e=urn:sheet） | ✅ PASS | {None: 'urn:part', 'e': 'urn:sheet', 'g': 'urn:part'} |
| b2-shell-locked | 抄送外壳声明锁定（默认/g=urn:other, e=urn:sheet） | ✅ PASS | {None: 'urn:other', 'e': 'urn:sheet', 'g': 'urn:other'} |
| b2-card-v-element-ns | 两份成品的 e:card 与编码项 e:v 元素均仍属于 urn:sheet | ✅ PASS | vol={urn:sheet}v cc={urn:sheet}v |
| b2card-status | 仅卡级声明权限的工单不可发布 | ✅ PASS | unpublishable |
| b2card-complete | 卡级权限回执 complete=false | ✅ PASS |  |
| b2card-diagnosis | 回执可查乙代码在两个读口均失真 | ✅ PASS | [{"kind": "qname_code", "target_id": "yi", "document": "volume", "locator": "cardbook/e:card/e:v", "token_index": 1, "lexical": "Oak", "expected_expanded": "Oak", "actual_expanded": "{urn:part}Oak"}, {"kind": "qname_code", "target_id": "yi", "document": "cc", "locator": "ccshell/e:card/e:v", "token_index": 1, "lexical": "Oak", "expected_expanded": "Oak", "actual_expanded": "{urn:part}Oak"}] |
| b2card-no-fake | 卡级工单不在顶层产出成品 | ✅ PASS |  |
| b3q-status | 首单 published | ✅ PASS | published |
| b3q-count | 首单最少改 6 处 | ✅ PASS | 6 |
| b3q-assignment | 首单最优分配 A=q B=r C=q D=r | ✅ PASS | A=q\|B=r\|C=q\|D=r |
| b3q-volume-expansions | 首单整册 A-D 四个代码读口均为 {urn:part}Oak | ✅ PASS | {"A": ["q:Oak", "urn:part"], "B": ["r:Oak", "urn:part"], "C": ["q:Oak", "urn:part"], "D": ["r:Oak", "urn:part"]} |
| b3q-cc-expansion | 首单抄送读口 C=q:Oak -> {urn:part}Oak | ✅ PASS | q:Oak->urn:part |
| b3q-c-identity | 首单同一张 C 卡在整册与抄送中字节相同 | ✅ PASS |  |
| b3q-root-decls | 首单册根只新增 q/r=urn:part，默认仍 urn:deck，k 保留 | ✅ PASS | {None: 'urn:deck', 'k': 'urn:keep', 'q': 'urn:part', 'r': 'urn:part'} |
| b3q-shell-bindings | 首单外壳 q=urn:part 且 s 绑定不同空间 | ✅ PASS | {None: 'urn:other', 'q': 'urn:part', 's': 'urn:other'} |
| b3q-code-element-ns | 四张卡编码项元素 <code> 自身仍属锁定默认空间 urn:deck | ✅ PASS | 4 code elements |
| b3q-remarks-locked | 四张卡普通备注标签仍属 urn:deck 且正文不变 | ✅ PASS | 4 remarks |
| b3q-issued-locked | 已发字段 k:issued 展开名与正文不变 | ✅ PASS | 已发字段（锁定，展开名不得变化） |
| b3q-published-qname-locked | 已发 QName 字段 k:Oak 仍展开为 {urn:keep}Oak | ✅ PASS | k:Oak->urn:keep |
| b3s-status | 另一单 published | ✅ PASS | published |
| b3s-count | 另一单最少改 7 处 | ✅ PASS | 7 |
| b3s-assignment | 另一单最优分配 A=p B=p C=s D=r | ✅ PASS | A=p\|B=p\|C=s\|D=r |
| b3s-volume-expansions | 另一单整册 A-D 均为 {urn:part}Oak | ✅ PASS | {"A": ["p:Oak", "urn:part"], "B": ["p:Oak", "urn:part"], "C": ["s:Oak", "urn:part"], "D": ["r:Oak", "urn:part"]} |
| b3s-cc-expansion | 另一单抄送读口 C=s:Oak -> {urn:part}Oak | ✅ PASS | s:Oak->urn:part |
| b3s-c-identity | 另一单同一张 C 卡在整册与抄送中字节相同 | ✅ PASS |  |
| b3s-root-decls | 另一单册根新增 p/r/s=urn:part，不声明 q | ✅ PASS | {None: 'urn:deck', 'k': 'urn:keep', 'p': 'urn:part', 'r': 'urn:part', 's': 'urn:part'} |
| b3s-shell-bindings | 另一单外壳 s=urn:part 且 q 绑定不同空间 | ✅ PASS | {None: 'urn:other', 'q': 'urn:other', 's': 'urn:part'} |
| b3s-code-element-ns | 四张卡编码项元素 <code> 自身仍属锁定默认空间 urn:deck | ✅ PASS | 4 code elements |
| b3s-remarks-locked | 四张卡普通备注标签仍属 urn:deck 且正文不变 | ✅ PASS | 4 remarks |
| b3s-issued-locked | 已发字段 k:issued 展开名与正文不变 | ✅ PASS | 已发字段（锁定，展开名不得变化） |
| b3s-published-qname-locked | 已发 QName 字段 k:Oak 仍展开为 {urn:keep}Oak | ✅ PASS | k:Oak->urn:keep |
| b3p-status | 无合法前缀卡工单为 partial | ✅ PASS | partial |
| b3p-complete | 部分回执 complete=false，不冒充完整成品 | ✅ PASS |  |
| b3p-count | 可修复的 A-D 仍按首单最优计 6 处 | ✅ PASS | 6 |
| b3p-e-unresolved | E 被列为无合法前缀卡 | ✅ PASS | [{"card": "E", "approved": [], "expected_uri": "urn:part", "reason": "no approved prefix resolves to the required expanded name in every reading port; card-internal declarations are locked", "shell_checks": []}] |
| b3p-e-distortion | 部分产物中 E 保持裸 Oak 并被默认 urn:deck 失真解析 | ✅ PASS | Oak->urn:deck |
| b3p-five-code-elements | 五卡卷的五个编码项元素均仍属 urn:deck（E 未被改写标记） | ✅ PASS | 5 code elements |
| b3p-abd-fixed | 部分产物中 A/B/D 已正确修复 | ✅ PASS |  |
| b3p-layout | 部分产物只落在 partial/ 子目录，顶层无成品 | ✅ PASS | ['partial', 'changes.diff', 'report.md', 'diff_volume.diff', 'diff_cc_q.diff', 'diff_C.diff', 'receipt.json'] |
| b3p-c-identity | 部分回执内 C 卡仍字节相同 | ✅ PASS |  |

## 工单结论

- `book1_publish`：`published`，改动 `3` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book1_publish/receipt.json`
- `book1_locked_jia`：`unpublishable`，改动 `0` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book1_locked_jia/receipt.json`
- `book2_cc_full`：`published`，改动 `4` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book2_cc_full/receipt.json`
- `book2_card_only`：`unpublishable`，改动 `1` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book2_card_only/receipt.json`
- `book3_extra_no_prefix`：`partial`，改动 `6` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book3_extra_no_prefix/receipt.json`
- `book3_order_q`：`published`，改动 `6` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book3_order_q/receipt.json`
- `book3_order_s`：`published`，改动 `7` 处，回执 `/Users/guo/Documents/GSB/1109/batches/personal-120-20261212/control/questions/GSB1109-PERSONAL-62521/workspace/gsb62521/out/book3_order_s/receipt.json`
