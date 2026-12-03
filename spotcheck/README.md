# spotcheck — CoNLL-U 语料抽检成卷与交接

把指定 CoNLL-U 句子按审校单次序交给两家阅读程序（甲 `jia`、乙 `yi`），为每份成品
补足**实际需要的** `# newdoc id` / `# newpar id` 作用域标记，并产出可审计的来源账、
待核记录、长档分段索引和带签名发布前缀的更替交接流程。

实现只做行级处理：普通词行、增强依存（`deps` 列）行、其他原注释、重复 `sent_id`
和词序全部原样保留；成品可用普通 `conllu.parse` 读回。

## 作用域身份规则

- 标记从**携带标记的那句**开始生效；同一句内按物理行顺序重放；`newdoc` 先清掉旧段落。
- 档案室用坐标三元组认文档/段落：`MarkerKey(source, sentence_index, marker_line_index)`
  = 原文件（源名）+ 原标记所在句（0-based 句序）+ 原标记在该句块内行序。
- 显示 ID（如两个源都叫 `D`/`p1`）只是标签，可以重复；目标文本里的边界事件 +
  来源账里的坐标锚点共同完成归属。

## 最小标记合成

对每个输出句，按“上一输出句后目标流实际生效的坐标作用域”决定本句需要的标记序列：

1. 目标文档坐标 ≠ 源句所属文档坐标 → 发 `newdoc`，标记行沿用该文档锚点的**原始行文本**
   （锚点可能在未选入成品的祖先句上，此时复制注入并记账）。
2. `newdoc` 后段落被清空；源句有段落锚点时再发 `newpar`。
3. 同文档内段落坐标变化 → 只发/保留 `newpar`。
4. 本句块自带的作用域行若仍是所需锚点 → 原位保留（`kept`）；若在当前句前语境下会造成
   错误重启或多余边界（重复句、乱序选句、同段相邻多选）→ 从该次出现中删除（`removed`）。
5. 缺少祖先标记、按 `sent_id` 解析命中多个原范围 → 记 `pending` 待核，绝不借用相邻文档补边界。

每个标记动作都写入来源账：`kept` / `injected` / `removed`、原始行、锚点坐标、目标行号、
原因；`markers_from_unselected_sentences(build)` 直接列出“取自未选进成品的原句”的标记。

## 命令行

```bash
# 运行完整小样 + 交接 + 待核 + 长档缓存场景，写入 deliverables/
python solve.py            # 等价于 python -m spotcheck demo
python -m spotcheck demo --out /path/to/out

# 按审校单为任意项目成卷
python -m spotcheck build --sheet deliverables/sample/review_sheet.json --reader jia
```

审校单 JSON 格式（路径相对 sheet 文件所在目录）：

```json
{
  "sources": {"A": "sources/A.conllu", "B": "sources/B.conllu"},
  "readers": {
    "jia": {"selection": [
      {"source": "A", "sentence_index": 1},
      {"source": "B", "sentence_index": 0},
      {"source": "A", "sentence_index": 2}
    ]},
    "yi": {"selection": [{"source": "A", "sentence_index": 1}, {"source": "A", "sentence_index": 2}]}
  }
}
```

单读者 sheet 也可直接用顶层 `"product"` + `"selection"`。`sentence_index` 为 0-based
（题目“第 2 句”即 `1`）；也可用 `{"source": "A", "sent_id": "..."}` 定位，但重复
`sent_id` 会触发 `ambiguous_source_range` 待核。

`build` 写出 `<sheet目录>/products/<reader>.conllu`、`ledger/<reader>.ledger.json`
和 `<reader>.ledger.verification.json`（conllu 回读 + 逐行校验）。

## Python API

```python
from spotcheck import SourceArchive, SelectionItem, build_product, verify_build
from spotcheck import markers_from_unselected_sentences, HandoffSession

archive = SourceArchive.from_files({"A": "A.conllu", "B": "B.conllu"})
jia = build_product(archive, [
    SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2),
], "jia")
assert verify_build(jia)["ok"]
jia_text = jia.text                      # 成品 CoNLL-U
borrowed = markers_from_unselected_sentences(jia)
```

交接（已发布前缀 → 替换中段 → 恢复旧句）：

```python
session = HandoffSession(archive, "jia", "handoff-run/jia",
                         prefix_length=2, initial_items=initial_sheet)
session.publish()                        # 写 v1 成品、来源账、签名前缀
result = session.apply_revision(new_sheet, "replace_middle")
assert result.equivalence["equal"]      # 与整份重开逐句一致
session.restore_initial("restore")       # 换回原句，成品字节回到 v1
```

- 前缀按字节签名（sha256），续读时从磁盘校验；前缀位置任何改动抛
  `HandoffHalted(code="boundary_inside_frozen_prefix")`，只停该家交接。
- 更替后增量成品与对新审校单的**整份重开**逐块/逐证据比对，不一致同样停 handoff。
- 长档：`build_or_load_cache` 一次建索引并按同作用域切段落 JSON；
  `query_cached_sentence` 用字节偏移 seek 读指定句，不重放上游。

`conllu.spotcheck` 是同一 API 的兼容再导出（`import conllu.spotcheck`）。

## 模块

- `spotcheck/model.py` — 坐标、标记、计划、账本条目、待核、异常等数据模型。
- `spotcheck/source.py` — 行级切块、作用域重放、坐标索引、同范围分段、缓存与 seek 查询。
- `spotcheck/builder.py` — 上下文感知的最小标记补丁与成品装配。
- `spotcheck/ledger.py` — 来源账序列化、未选中原句标记审计、逐句归属索引。
- `spotcheck/verify.py` — 普通 `conllu` 回读、行级不变量与累计作用域校验。
- `spotcheck/handoff.py` — 签名前缀、断点续读、替换/恢复、冻结强制与等价校验。
- `spotcheck/scenario.py` — 题目小样与验收交接的可复现编排（生成 `deliverables/`）。
- `spotcheck/cli.py` / `spotcheck/__main__.py` — 命令行。
- `tests/test_spotcheck.py` — 22 个验收测试，逐条对应题目规则。
