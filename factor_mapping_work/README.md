# 多 RDS 因子共用等级字典映射

把多个 RDS 因子列的原等级映射到一份共享的新等级字典，在硬约束下取总费用
最低的方案，并给出实际的新字典顺序。

## 规则对应

- 原文件用 `rdata` 读取，旧 `levels` 与 `ordered` 属性一并入账
  （`factor_mapping/rds_reader.py`）。
- 审批表按 `(列, 原等级)` 给出有限的候选目录别名及费用，候选顺序即原审批
  级顺序（`factor_mapping/model.py` 的 `LevelApproval`）。
- 不同列的同义等级可合并到同名新项，也可分名；同一列的不同原等级必须映成
  不同新项（列内单射，求解器用 `used_items` 强制）。
- 有序列相邻原等级产生一条新项次序边；自环（同列两原级映同项）被单射规则
  排除。新字典必须是所有次序边的公共拓扑序，无解时报告环。
- 当前没出现的等级仍是变量，保留候选、单射与次序边；NA 不占类别项。
- 无序列只核列内一一对应，不产生任何次序边。

## 优化与决胜

1. 总费用最低（分支限界，后缀最小费用做下界剪枝）。
2. 同价先按原审批级的候选下标元组比较。
3. 再按字典项名序：固定约束下用最小堆 Kahn 取字典序最早的拓扑序。

规划只使用压缩后的列描述（levels、ordered、observed、NA 数、长度），长因子
成段重复的码不会被展开成行后再选。

## RDS 夹具与冻结

`factor_mapping/factory.py` 用自定义写入构造器把因子写成 RDS：

- 有序因子写 R 类 `c("ordered", "factor")`，恢复 `ordered` 属性；
- NA 位置写 R 整数 NA 哨兵，读回后保留原 NA。

夹具写入后由 `runner.write_manifest` 记录 sha256，求解前 `verify_manifest`
校验冻结状态；普通 RDS 读取仍走未改动的 `rdata.read_rds`。

## 场景

| 场景 | 设定 | 结果 |
| --- | --- | --- |
| A | 默认费用，两列免费合并 m/l | 免费合并成环；全目录最低费用 5，按候选顺序拆 Medium 到 m2 |
| B | l2(1) 比 m2(5) 便宜 | 只拆 Large 到 l2，Medium/M 共用 m，费用 1 |
| C | 签单强制 Large 与 L 共用 l | 只能拆 Medium 到 m2，费用 5 |
| D | 两项共用都签死 | 无解，报告 l 与 m 的次序环 |
| E | col3 零次出现的 l2 封住 B 的拆法 | 改拆 Medium，费用 5，并给出真实字典序 |
| E0 | col3 零次出现但不封解的 xl | B 的便宜拆法保留，费用 1 |
| F | 追加无序列，显示字样与 col1 相同 | 独立原级独立成项，无次序边 |

## 运行

```bash
# 生成冻结夹具、求解全部场景并写报告
PYTHONPATH=factor_mapping_work .venv/bin/python -m factor_mapping.runner

# 测试（22 项）
.venv/bin/python -m pytest factor_mapping_work -q
```

报告写入 `out/`：每个场景的 `.txt`/`.json`、`outcomes.json` 与含各夹具
levels/ordered/计数/NA 的 `reconcile.json`；夹具与冻结清单在 `fixtures/`。
