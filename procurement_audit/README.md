# procurement_audit：采购筛选串新旧词法迁移审计

数据组把保存的旧筛选串迁到新词法。旧串里 `or`/`and` 平级，部分串可按两种
括号读通；本工具用 Lark Earley 把**所有实际可能的解释**枚举出来，在允许业务域
和采购单上核验“会命中哪些单”。

## 判定口径

- `EQUIVALENT`：所有解释在批准域内命中同一批单，可以迁移；
- `DIVERGENT`：解释之间命中不同，报告给出一条可区分的原条件词范围和订单
  （优先真实采购单，无匹配订单时给域内合成反例）；
- `PENDING_REVIEW`：域约束/订单数据不足以决定某段（条件取值缺失），保留待核。

解释按真值表签名做布尔语义归并。例如 8 个操作符的长串有 1430 棵原始括号树
（Catalan C₈），只对应 4 种互异布尔函数，因此报告只出 4 条解释记录，
`raw_tree_count` 字段保留每种解释覆盖的原始树数量。

## 两套语法（`grammar.py`）

- 旧词法 `LEGACY_GRAMMAR`：`expr OR expr | expr AND expr` 平级、无优先级，
  Earley `ambiguity='explicit'` 返回 `_ambig` 节点；
- 新词法 `CANONICAL_GRAMMAR`：`and` 优先级高于 `or`，语法无歧义，Earley/LALR
  结果一致。旧语法走标准消歧（`ambiguity='resolve'`）选出的树与新词法相同，
  既有“按标准规则选树”的调用保持不变。

## 使用

```python
from procurement_audit import Domain, audit_condition

domain = Domain.unrestricted(("A", "B", "C"))
orders = [{"id": "PO-1", "A": True, "B": False, "C": False}]
report = audit_condition("A or B and C", domain, orders)
print(report.verdict)          # DIVERGENT
print(report.witness.order_id) # PO-1
```

域内恒真限制用 `domain.restricted(C=True)`；自定义业务域用
`Domain.from_allowed(variables, rows)`。

## 演示与测试

```bash
python -m procurement_audit.demo
python -m pytest procurement_audit/tests/test_audit.py \
    -o testpaths= -o python_files="test_*.py" -p no:rerunfailures
```

演示覆盖：

1. 含混串 `A or B and C` 在 A 真 C 假时两种括法取数不同，给出两种命中集合与
   出问题的原词范围 `[0:12]`；
2. 限制到 C 恒真后，批准域内两种解释等价（可迁），但报告仍标注原语法存在
   另一种括法；
3. 含多个相同公共条件的长合成串，1430 棵树归并为 4 条语义解释；
4. 订单缺条件取值时判 `PENDING_REVIEW`，不擅自下结论。
