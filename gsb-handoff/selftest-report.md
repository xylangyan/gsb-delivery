# GSB1109-PERSONAL-43889 自检报告（真实 ruby-hocon 解析）

本报告由 `gsb-handoff/optimizer.rb --selftest` 生成，材料为 `gsb-handoff/selftest/bundle/` 中复刻题面拓扑的最小实例（名称为示意，机制与题面一致）。

## 材料包发现

- 操作数: 7
- 站点: cloud(cloud-root.conf, 2 场景); idc(idc-root.conf, 1 场景)
- 备注: 

## 基线（不选任何改动）实际解析

- 站点 `cloud` / 环境 `cloud-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta", "src-cloud-local"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
- 站点 `cloud` / 环境 `cloud-env-list`（CLOUD_COLLECTOR_SOURCE_OVERRIDE.0="src-env-a", CLOUD_COLLECTOR_SOURCE_OVERRIDE.1="src-env-b"）
  - `cloud-collector.sources` => ["src-env-a", "src-env-b", "src-cloud-local"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
- 站点 `idc` / 环境 `idc-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]

基线断言失败: - 云区[cloud-default-unset] cloud-collector.sources 仍含待移除源 src-gamma: ["src-alpha", "src-beta", "src-gamma", "src-delta", "src-cloud-local"]

## 伪解复核: OP-DEL-CLOUD-TOP（撤走云区顶层拼接赋值（题面伪解一：变量缺省时旧源经共享 include 回来），成本 1.0）

- 约束: 满足
- 解析错误: 无
- 需求断言:
  - ✗ 云区[cloud-default-unset] cloud-collector.sources 仍含待移除源 src-gamma: ["src-alpha", "src-beta", "src-gamma", "src-delta"]

实际来源:

- 站点 `cloud` / 环境 `cloud-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
- 站点 `cloud` / 环境 `cloud-env-list`（CLOUD_COLLECTOR_SOURCE_OVERRIDE.0="src-env-a", CLOUD_COLLECTOR_SOURCE_OVERRIDE.1="src-env-b"）
  - `cloud-collector.sources` => ["src-env-a", "src-env-b"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
- 站点 `idc` / 环境 `idc-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]

## 伪解复核: OP-EDIT-SHARED-LIST（只改共享列表删掉 src-gamma（题面伪解二：第三任务与机房原来源同时消失），成本 2.0）

- 约束: 满足
- 解析错误: 无
- 需求断言:
  - ✗ 第三任务[cloud/cloud-default-unset] task-third.sources 丢失必需源 src-gamma: ["src-alpha", "src-beta", "src-delta"]
  - ✗ 第三任务[idc/idc-default-unset] task-third.sources 丢失必需源 src-gamma: ["src-alpha", "src-beta", "src-delta"]
  - ✗ 机房[idc-default-unset] idc-collector.sources 与审过范围不一致: 实际 ["src-alpha", "src-beta", "src-delta"] 期望 ["src-alpha", "src-beta", "src-gamma", "src-delta"]

实际来源:

- 站点 `cloud` / 环境 `cloud-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-delta", "src-cloud-local"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-delta"]
- 站点 `cloud` / 环境 `cloud-env-list`（CLOUD_COLLECTOR_SOURCE_OVERRIDE.0="src-env-a", CLOUD_COLLECTOR_SOURCE_OVERRIDE.1="src-env-b"）
  - `cloud-collector.sources` => ["src-env-a", "src-env-b", "src-cloud-local"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-delta"]
- 站点 `idc` / 环境 `idc-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-delta"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-delta"]

## 枚举结果

- 合法组合总数（满足依赖约束）: 96
- 同时满足全部解析断言的组合数: 24

## 最省组合

- 操作: OP-CREATE-CLOUD-FRAGMENT + OP-REPLACE-TOP-WITH-INCLUDE
- 总成本: 3.0
- 应用日志: OP-CREATE-CLOUD-FRAGMENT:create_file; OP-REPLACE-TOP-WITH-INCLUDE:replace_with_include

### 最省组合下两个采集器与第三任务的实际来源

- 站点 `cloud` / 环境 `cloud-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-delta", "src-cloud-local"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
- 站点 `cloud` / 环境 `cloud-env-list`（CLOUD_COLLECTOR_SOURCE_OVERRIDE.0="src-env-a", CLOUD_COLLECTOR_SOURCE_OVERRIDE.1="src-env-b"）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-delta", "src-cloud-local"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
- 站点 `idc` / 环境 `idc-default-unset`（变量缺省(unset)）
  - `cloud-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `idc-collector.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
  - `task-third.sources` => ["src-alpha", "src-beta", "src-gamma", "src-delta"]
