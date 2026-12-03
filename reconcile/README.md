# Usage 换版对账工具

只调用本仓库 `docopt` 的解析接口，不启动任何 Usage 中描述的程序。

## 口径

- 每个采集代码版本固定三样东西：`ParseScheme`（Usage 分支、Options 选项表、
  `options_first`）和 `ReadManifest`（收件键读取清单）。
- 解析一律 `default_help=False`，不触发自动帮助/版本出口；拒绝就是库抛出的
  `DocoptExit`，记为"待处理"，不另写准入规则。
- 读取位置逐位指定 `ReadPosition.attr(...)`（读 `ParsedOptions` 实际属性）或
  `ReadPosition.dict(...)`（读原样字典键），收件键按清单顺序组成元组。
- 三态分开：`ACCEPTED`（拿到非 None，原类型保留）、`NONE_VALUE`（拿到 None）、
  `MISSING`（仅字典读取可能出现，键确实不在字典里；属性读取无此态）。

## 复用与撤回

- 批单按交接次序分配号码，同号段可重用一份精确 argv 模板；原库只按
  "模板 × 版本"有限解析并缓存回条，长档不逐批单调原库（见 `parse_calls`）。
- 方案与清单实际口径相同、argv 相同且未被本次替换点名的模板，沿用原回条。
- 清单可撤回（`withdraw_manifest`），撤回后已签回条仍可按批单号查询。

## 运行

```
.venv/bin/python -m demo.run
.venv/bin/pytest -q
```

- `demo/ledger.py`：题面各场景的版本、模板、批单台账。
- `demo/run.py`：有向变化件数与首个批单号、逐批单取值出处、迁入迁出、
  撤回、回条沿用、分支移除换仓理由的完整报告。
- `tests/test_reconcile.py`：基于真实 `ParsedOptions` 的验收测试。
