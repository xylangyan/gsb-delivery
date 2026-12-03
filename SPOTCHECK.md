# GSB1109-PERSONAL-59933 语料抽检成卷 — 实现与验收对照

本仓库在 `conllu` 6.1.1 快照上新增 `spotcheck` 包（`spotcheck/`），实现题目要求的
CoNLL-U 审校单抽检、作用域标记最小补足、来源账、待核、长档分段缓存与带签名前缀的
更替交接。兼容入口 `import conllu.spotcheck`；一键复现：

```bash
.venv/bin/python solve.py            # 生成 deliverables/ 全部成品与报告
.venv/bin/python -m pytest -q       # 169 passed（含 tests/test_spotcheck.py 22 条）
```

## 条款 → 落点

- 坐标认文档/段落（原文件 + 标记所在句 + 标记位置），显示 ID 可重复：`spotcheck/model.py` `MarkerKey`、`spotcheck/source.py` 作用域重放；测试 `TestCanonicalSmallSample::test_jia_same_display_name_keeps_distinct_document_restarts`。
- 甲=A2/B1/A3、乙=A2/A3；甲三处各归原文档（同名 D 不混淆），乙仅第二处换段：
  `deliverables/sample/products/jia.conllu`、`yi.conllu`；`tests/test_spotcheck.py` `TestCanonicalSmallSample`。
- 最小标记合成：沿用原标记、只动必要作用域行、错误重启删除、相邻同段不加界：
  `spotcheck/builder.py` `plan_position`；测试 `TestMarkerMinimality`。
- 普通词行/增强依存/其他注释/重复 sent_id/词序不变，普通 conllu 可读回：
  `spotcheck/verify.py`；`deliverables/sample/ledger/*.verification.json`。
- 来源账查“标记取自未选进成品的原句”：`spotcheck/ledger.py` `markers_from_unselected_sentences`；
  `deliverables/sample/ledger/jia.audit.json`、`yi.audit.json`。
- 更替选段按真实成品句前语境校核、可换回原句：`spotcheck/handoff.py` `HandoffSession.apply_revision/restore_initial`
  （每次先重读 `products/<id>.current.conllu` 校验签名前缀完好）；`deliverables/handoff/handoff_report.json`。
- 缺祖先标记 / 两个原范围分不清 → 待核，不借相邻文档：`spotcheck/model.py` `PendingIssue`、
  `builder.py` 问题码；`deliverables/pending/pending.json`；测试 `TestPendingRecords`。
- 长档同范围成段保存、按输出句查询不重放整档：`source.py` `build_or_load_cache/query_cached_sentence`；
  `deliverables/cache/`；测试 `TestSegmentCache`。
- 两家先签已发布前缀、前缀末态约束后缀、标记只能改批准位置：`handoff.py` `PrefixSignature`
  （sha256 + 断点末态坐标 + 前缀逐块引用），增量装配以前缀末态为种子且前缀字节原样复用。
- 同一批准原句在两家不同位置更替；共享源另一文档需重发 `newdoc` 时，另一家同句同段继续不得
  多发边界：`TestHandoff::test_cross_target_same_sentence_boundary_rule` 与
  `handoff_report.json` 的 `cross_target_same_sentence_boundary_difference`。
- 从发布断点续读，两家分别“先替换中段、再恢复旧句”，逐句源范围与证据与整份重开一致；
  冻结位置外无法补边界时仅停该家交接：`TestHandoff`（含磁盘续读 `test_resume_from_confirmed_checkpoint_on_disk`
  与 `test_frozen_prefix_change_halts_only_that_handoff`）；报告 `halt_demo`。

产物清单与逐文件说明见 `deliverables/README.md`；API 与审校单格式见 `spotcheck/README.md`。
