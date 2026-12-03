# U+E001 / U+E002 合档案卷

两台 TrueType 小卷，unitsPerEm 均为 1000，普通 glyf 合档。

## 输入（`fonts/`）

- `old_archive.ttf`：旧台。`box` 同时占名义 U+E001、U+E002；format14 中
  U+E002 U+FE0F 是默认条目，实际也到 `box`。
- `new_archive.ttf`：新台。U+E001→`paintP`、U+E002→`paintQ`，带空的
  cyrl/dflt `locl` 脚手架，供合并器填入单替换。
- `new_archive_P.ttf`、`new_archive_Q.ttf`：只含一个码位的新台对照卷。

## 脚本

- `build_fonts.py`：造上述输入卷。
- `merge_case.py`：朴素合档（对照）与签批方案合档。
- `acceptance.py`：TTFont 重开并按名义 cmap、变体记录、cyrl locl 三路
  对照 GID 与图样来源，生成 `out/signoff.txt`。

复核：

```
python3 build_fonts.py && python3 merge_case.py && python3 acceptance.py
```

## 签批方案要点（新增字形最少：仅 1 个）

朴素合档时两个码位名义上都指向 `box`，合并器对同一旧字形只保留一次
locl（`box→paintP`），第二条冲突被日志丢弃，两码位塌缩到同一符号。

方案：旧卷置首保证 `box` 锁定 GID 1；合档后在末尾追加 1 个与 `box`
同坐标、同 advance 的别名 `boxQ`，名义 U+E002 指向它，并把 cyrl/dflt
单替换 locl 扩成 `box→paintP`、`boxQ→paintQ`；同时将 U+E002 U+FE0F
变体条目由默认改为显式 `box`，防止随名义映射漂移。

## 输出（`out/`）

- `merged_archive.ttf`：交付卷。
- `merged_P_only.ttf`、`merged_Q_only.ttf`：单码位 locl 对照。
- `control_naive_merge.ttf`：朴素合档失败对照（不出件）。
- `control_permission_withdrawn.ttf`：变体条目保持默认，U+E002 U+FE0F
  漂移到 `boxQ` GID 5 的失守对照（不出件）。
- `signoff.txt`：签收记录。
