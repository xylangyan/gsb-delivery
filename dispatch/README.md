# 发送台规划器 · GSB1109-PERSONAL-60178

在冻结的 ZipKit `auto_rename_duplicate_filenames` 行为之上，解决“按批准时段选序、
总价最小、全部接收票签收路径可读”的发送计划问题，并用**真正的 ZipKit 写口**封出
小件 ZIP、用 rubyzip/ZipKit 重开核对。

本目录不修改 `lib/zip_kit/**`（发送口行为保持冻结）；所有新增代码自成一体，
仅依赖仓库内的 `zip_kit` 与 `.gsb/Gemfile` 中的 `minitest`、`rubyzip`。

## 结论（本工单）

- 可签收核心批 **A/B/C** 的最优计划：**A → C → B**（A 首发；A、C 为签在一起的
  `G-AC` 组且连续），最低总价 **6**，同价时段 W2（12:00–13:00，费用 6）与
  W3（18:00–19:00，费用 6）按审批单原序取 **W2**。
- 真实写口命中：`A: plan.tar.gz → plan.tar.gz`（文件，序号 1）；
  `C: plan (1).tar.gz/receipt.txt → 同名`（文件，序号 2，隐式注册目录
  `plan (1).tar.gz`）；`B: plan.tar.gz → plan (2).tar.gz`（文件，序号 3）。
  B 的 `(1)` 候选被 C 的隐式目录占住，基础名被 A 的文件占住。
- 坏序 **A → B → C**：B 先取走 `plan (1).tar.gz`（文件），C 写入时
  `ZipKit::PathSet::DirectoryClobbersFile`（`plan (1).tar.gz` 已是 B 的文件）。
- 加入必须发的 **D `plan (2).tar.gz/preview.txt`** 后，整单**不存在**全签收计划：
  签收位置 `plan (2).tar.gz` 被 B 签为文件、被 D 的父路径要求为目录，角色冲突与
  顺序无关。审批原序推荐轨迹 **A→C→B→D** 中，造成占住的实际先写动作是
  **B 成功写入 `plan (2).tar.gz`（文件）**，随后 D 的写口动作被拒绝（不写本地头、
  不占名）。对照序 **A→C→D→B** 中 D 先建目录，B 被改号到 `plan (3).tar.gz`，
  B 的签收路径不可读（写口不报错但签收失败）。
- 字面自带 `(1)` 的普通同后缀附件探针：两件正文完全相同的 `plan (1).tar.gz`
  （CRC 相同）分别命中 `plan (1).tar.gz` 与原位递增的 `plan (2).tar.gz`，
  不会产生 `plan (1) (1).tar.gz` 之类的额外段，`.tar.gz` 多段扩展保持完整。
- 长命名族：21 件混合实例由目标导向回溯（21 个搜索节点）找到全签收顺序并只封一个
  真实整包；40 件同名 `dup.tar.gz` 的编号段压缩为 `base + (1..39)` 一个连续区间，
  真实封包重开 40 条全部可读。

完整表格与因果轨迹见 `output/report.md`，机器可读结果见 `output/plan.json`，
真实 ZIP 产物见 `output/*.zip`。

## 运行

```bash
# 端到端：规划 + 真实封包 + 重开校验 + 生成 report.md / plan.json
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/run_demo.rb

# 测试（29 个用例 / 350 断言，含与真实 UniquifyFilename 的差分测试）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/run_tests.rb

# 对任意工单 JSON 出计划（核心批）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/bin/dispatch_plan \
  --work-order dispatch/work_orders/gsb1109-60178-core.json --out-dir /tmp/out

# 长批用压缩状态回溯
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/bin/dispatch_plan \
  --work-order dispatch/work_orders/long_family.json --mode family --out-dir /tmp/out
```

CLI 退出码：`0` 找到计划；`2` 工单不可行（写出 `diagnosis.json`）；`1` 输入/用法错误。

## 目录

- `lib/dispatch/model.rb` — 工单模型与 JSON 加载/校验（UTF-8 相对路径、时段、费用、
  送件组、接收票路径、先后约束）。
- `lib/dispatch/name_family.rb` — 逐字镜像 `ZipKit::UniquifyFilename` 的候选链
  （含 `.tar.gz`/`.zip` 双扩展与词尾既有 `(n)` 原位递增），以及连续编号段压缩台账。
- `lib/dispatch/replay.rb` — 快照事务式演练；命名与占用判定直接调用真实
  `ZipKit::UniquifyFilename` + `ZipKit::PathSet`；记录探测链、提前占住者与文件/目录角色。
- `lib/dispatch/planner.rb` — `Planner#exhaustive`（小组/约束全枚举 + 费用最优 +
  审批原序字典序 tie-break）与 `FamilySearch`（长批目标导向回溯、占用指纹记忆化、
  节点上限）。
- `lib/dispatch/diagnosis.rb` — 与顺序无关的文件/目录签收冲突分析，及候选顺序的
  因果轨迹（被占签收位置 + 首个实际写动作）。
- `lib/dispatch/verifier.rb` — 用真实 `ZipKit::Streamer`（`auto_rename_duplicate_filenames: true`）
  封包，rubyzip 重开并逐条核对签收路径、角色与字节。
- `lib/dispatch/report.rb` — 中文 Markdown 报告渲染。
- `work_orders/*.json` — 本工单的四个实例：核心批、整单（含 D）、字面 `(1)` 探针、长族。
- `test/*_test.rb` — minitest 套件。
- `output/` — 最近一次运行生成的报告、JSON 与真实 ZIP。

## 工单 JSON 约定

```json
{
  "ticket": "GSB1109-PERSONAL-60178",
  "cost_mode": "flat",
  "windows": [
    { "id": "W2", "label": "12:00-13:00", "cost": 6, "approval_index": 1 }
  ],
  "groups": [
    { "id": "G-AC", "label": "A/C 签在一起", "member_ids": ["A", "C"], "approval_index": 0 }
  ],
  "constraints": [
    { "kind": "before", "before_id": "A", "after_id": "C" },
    { "kind": "first", "id": "A" }
  ],
  "items": [
    { "id": "B", "approval_index": 1, "requested": "plan.tar.gz", "kind": "file",
      "body": "原始字节（UTF-8 字符串）", "receipt": "plan (2).tar.gz",
      "group_id": null, "must_be_first": false }
  ]
}
```

- `cost_mode`：`flat`（每个被使用的时段只收一次费，全部块可共用最低价时段）或
  `per_block`（每个送件块按所选时段计费）。
- `receipt` 缺省等于 `requested`；它是“该原件最后必须可读的 ZIP 路径”。
- `kind: "directory"` 表示显式空目录（写入时自动补尾 `/`）；文件路径中的父目录由
  ZipKit 隐式注册，同样参与占用与冲突。
- 规划器只在内存演练（不按每种顺序封包）；只有胜出顺序会经真实写口封出整包。
