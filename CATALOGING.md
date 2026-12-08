# catalogplan — 无碰撞、最低代价、可复核的编目计划

几套书交同一册目录时，本工具为每套书从**已批准的模板**中选定一种，用
ebookmeta 的真实模板引擎生成接收文件名，在接收端规范化后保证无碰撞，
并使总代价最低。已签发的旧卷与已签保留位绝不被占用；无法可行时退件并
给出实际冲突的源书与接收名称。

## 模型

- **每套（series）只能采用一种已批准模板**：求解器为每套从
  `templates` 中恰好选一种，全目录共享。
- **接收端规范化（`receiver-fold-v1`）**：看起来不同的候选名在接收端
  可能折成同一实际文件名。规范化按路径分量进行：NFC 组合 → 去首尾空白、
  去末尾点 → Unicode casefold；`/` 与 `\` 等价，空分量与 `.` 分量丢弃。
  所有碰撞判定都在规范化后的名字上进行（见
  `catalogplan/normalize.py`）。
- **固定名（不可占）**：成品目录里已存在的旧卷文件、清单中已签的
  `reserved` 保留位、以及任何卷的 `current_name`（已签发名）。新补交
  不能借改名占掉任何原卷的名。
- **已签发卷继续可重开**：带 `current_name` 的卷，所选模板必须重现其
  已签发名（规范化相等），否则该模板对该套不可行——不允许改名旧卷。
- **补交碰撞**：同一轮计划里包含补交卷，跨套、跨卷的规范化名全部
  参与碰撞检查，因此"过后补交一卷让两套原本互不相撞的名字落到一起"
  会在计划阶段被发现并规避（或退件）。

## 代价模型

```
总代价 = Σ 所选模板 cost + Σ 每个新交卷的 submit_cost（默认 1）
```

- `keep`（已签发卷保持原名）代价 0；
- 模板 `cost` 在清单中声明（默认 0）；
- 求解器用确定性的分支限界法求**精确最小代价**（同代价按清单顺序
  取先者，结果可复现、可复核）。

## 读取预算与增量

- **冷跑**：每册正文恰好读一遍（单次 `read` 同时供元数据解析与 md5），
  预算为 `ceil(1.1 × 册数)`；计划 JSON 的 `read_stats` 记录
  `body_reads / read_budget / within_budget`，可供验收。
- **增量**：元数据与"（卷 × 模板）求名结果"持久化在缓存
  （默认 `<目录>/.catalogplan-cache.json`，按 size+mtime_ns 失效）。
  随后只换一条许可的小改动（补交一卷、改一条模板许可等）时，未变的卷
  不再读取、不再重新求名，耗时远低于冷跑一半（见
  `bench_catalogplan.py`：300 册冷跑 ~0.1s、补交一卷 ~0.03s）。

## 清单（manifest）格式

```json
{
  "catalog_dir": "catalog",
  "author_pattern": "#l{ #fi.}",
  "submit_cost": 1,
  "reserved": ["Signed/Slot.fb2"],
  "series": [
    {
      "id": "foundation",
      "templates": [
        {"id": "t1", "filename_pattern": "#Author/{#Series/}{#Padnumber. }#Title",
         "author_pattern": "#l{ #fi.}", "cost": 0},
        {"id": "t2", "filename_pattern": "{#Abbrseries/}{#Padnumber. }#Title", "cost": 2}
      ],
      "volumes": [
        {"path": "books/f1.fb2", "current_name": "Asimov I/Foundation/01. Foundation.fb2"},
        {"path": "books/f2.fb2"}
      ]
    }
  ]
}
```

相对路径以清单文件所在目录为基准。注意 ebookmeta 模板语义：最终串中
至少要有一个非空占位符，否则整串折为空（因此字面量前缀要与占位符
同级，如 `Old/#Title`，而不是 `Old/{#Title}`）。

## 使用

```bash
# 出计划（退件时退出码 2，stderr 与计划 JSON 中列出实际冲突）
.venv/bin/python -m catalogplan plan manifest.json -o plan.json

# 执行：把新交卷复制进目录（绝不覆盖/改名/删除任何既有文件）
.venv/bin/python -m catalogplan apply plan.json --source-base .

# 验收：真实目录与计划一致、目录内无规范化碰撞、保留位未被占
.venv/bin/python -m catalogplan check plan.json
```

计划 JSON 可复核：每套所选模板、每卷的 `receiving_name` 与
`normalized_name`、`keep/submit` 动作、总代价、读取统计、规范化版本。

## 退件报告

无可行方案时 `status: "rejected"`，`conflicts` 给出实际冲突：

- `cross`：两套折到同一接收名（含双方源书路径与接收名）；
- `internal`：同套两卷折到同一接收名；
- `fixed`：撞上旧卷文件 / 已签保留位 / 他卷已签发名（含占用方）；
- `issued-mismatch`：模板会改动已签发卷的名；
- `unsafe-name`：接收名会逃出目录（绝对路径等）。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v   # 29 项测试
.venv/bin/python bench_catalogplan.py 50            # 300 册冷跑+增量基准
```
