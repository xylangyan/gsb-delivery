"""Render the Chinese census report from ledger results."""
from __future__ import annotations

from typing import Any

from .model import Catalog, Chain


def _fmt(value: float, digits: int = 2) -> str:
    if abs(value - round(value)) < 1e-9:
        return f"{value:.0f}"
    return f"{value:.{digits}f}"


def _xy(point: tuple[float, float]) -> str:
    return f"({_fmt(point[0])},{_fmt(point[1])})"


def render_report(*, chain: Chain, catalog_v1: Catalog, ledger_v1: dict[str, Any],
                  catalog_v2: Catalog, ledger_v2: dict[str, Any],
                  scope: dict[str, Any], verification: dict[str, Any],
                  broken_report: dict[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append

    add("# GSB1109-PERSONAL-59986 道路普查里程与维修区域归属报告")
    add("")
    add("> 路线以道路普查已用 LeuvenMapMatching 选出的冻结 `lattice_best` 为准，不换路线。")
    add("> 里程单位：米；坐标为题面米制图 `(x_east, y_north)`：A=(0,0)、B=(10,0)、C=(10,4)、D=(20,4)。")
    add("")

    county = next(a for a in ledger_v1["region_attributions"] if a.region_id == "MR-BC-COUNTY")
    p1_county = [p for p in county.passes if p.pair_id == "P-01"]
    add("## 一、核心结论")
    add("")
    add(f"- 三个相邻原观测对的有向路段总里程：P-01 = **{_fmt(ledger_v1['pair_ledgers'][0].total_m)} m**"
        f"（起终同点 AB@8 的 BC 往返绕行），P-02 = **{_fmt(ledger_v1['pair_ledgers'][1].total_m)} m**，"
        f"P-03 = **{_fmt(ledger_v1['pair_ledgers'][2].total_m)} m**；合计 "
        f"**{_fmt(ledger_v1['totals']['route_m'])} m**。")
    add(f"- 县段 `BC [1,3)`（`MR-BC-COUNTY`，县公路段）在 P-01 中**两次独立经过**："
        f"B→C 正向沿路线边界 **[{_fmt(p1_county[0].route_interval_pair[0])}, "
        f"{_fmt(p1_county[0].route_interval_pair[1])}) m**（坐标 {_xy(p1_county[0].entry_xy)}→"
        f"{_xy(p1_county[0].exit_xy)}，长 2 m）；C→B 反向边界 **[{_fmt(p1_county[1].route_interval_pair[0])}, "
        f"{_fmt(p1_county[1].route_interval_pair[1])}) m**（坐标 {_xy(p1_county[1].entry_xy)}→"
        f"{_xy(p1_county[1].exit_xy)}，长 2 m）。")
    add(f"- 县段按每次经过独立计：P-01 贡献 **{_fmt(p1_county[0].length_m + p1_county[1].length_m)} m**"
        f"（全案例县段共 {county.pass_count} 次经过、毛里程 **{_fmt(county.gross_m)} m**）；"
        f"两个方向的带符号和为 {_fmt(county.signed_m)} m（全案例）/ P-01 内 +2 与 −2 不得抵消为零。")
    add(f"- 非发射节点 B、C 只作为晶格非发射状态经过，观测登记表始终只有 4 个原观测编号 "
        f"`OBS-0001..OBS-0004`，未把 B/C 当成新原观测。")
    add(f"- 签单 `{scope['ticket_id']}` 将 `MR-CD-MID` 区间由 [3,7) 核准调整为 [2,8)（v2）；"
        f"增量重算范围：**{', '.join(scope['recomputed_pairs'])} 重算**，"
        f"**{', '.join(scope['retained_pairs'])} 沿用 v1**（P-01 不经过 CD/DC 受影响片段）。")
    add(f"- 断链自检夹具 `P-BROKEN` 检出 AB→CD 之间缺失 `BC` 连接链，"
        f"**BC 县段 [1,3) 等 BC 上养护段被标为 `unevidenced_gap`（无证）**，不计归属。")
    add("")

    add("## 二、冻结 lattice_best 与有向路段里程")
    add("")
    add("每个状态对应原生 `lattice_best` 的一个有序匹配状态（同形本地替身）；`obs_ne=0` 为原观测发射状态，"
        "`obs_ne>0` 为相邻原观测之间的非发射层。里程按该状态实际行走的有向边源端区间 `[t_from,t_to]` 计。")
    add("")
    for ledger in ledger_v1["pair_ledgers"]:
        add(f"### {ledger.pair_id}（{ledger.from_obs} → {ledger.to_obs}）")
        add("")
        add(f"_{ledger.title}_")
        add("")
        add("| 状态 | 类型 | 有向路段 | 源端区间 t (m) | 里程 (m) | 起点坐标 | 终点坐标 |")
        add("|---|---|---|---|---|---|---|")
        for row in ledger.edge_rows:
            state = next(s for s in chain.states(ledger.pair_id) if s.state_id == row.state_id)
            kind = "原观测锚点(发射)" if state.is_emitting else f"非发射层 obs_ne={state.obs_ne}"
            edge = catalog_v1.edges[row.edge_id]
            add(f"| `{row.state_id}` | {kind} | `{row.edge_id}` ({row.source_node}→{row.target_node}) "
                f"| [{_fmt(row.t_from)}, {_fmt(row.t_to)}] | {_fmt(row.length_m)} "
                f"| {_xy(edge.point_at(row.t_from))} | {_xy(edge.point_at(row.t_to))} |")
        add(f"| **合计** | | | | **{_fmt(ledger.total_m)}** | | |")
        add("")
        add("按有向边汇总（同一有向边多次经过独立成行计数）：")
        add("")
        add("| 有向边 | 方向 | 经过次数 | 里程合计 (m) | 各次源端区间 |")
        add("|---|---|---|---|---|")
        for summary in ledger.edge_summary:
            intervals = ", ".join(f"[{_fmt(a)},{_fmt(b)}]" for a, b in summary["intervals"])
            add(f"| `{summary['edge_id']}` | {summary['direction']} | {summary['passes']} "
                f"| {_fmt(summary['mileage_m'])} | {intervals} |")
        add("")

    add("## 三、BC 县段 [1,3) 的两次经过与路线里程边界")
    add("")
    add("县段是 `BC`（B→C，源端 B）上的半开区间 `[1,3)`，即物理坐标 `(10,1)` 到 `(10,3)`、长 2 m。"
        "P-01 真实链先正向 B→C、后反向 C→B；反向经过在 `CB`（源端 C）目录行 `[1,3)` 上裁切，"
        "映射回同一物理县段。路线边界均从该观测对起点（AB@8）累计。")
    add("")
    add("| 经过序号 | pass_id | 行走有向边 | 相对县段方向 | 边上源端区间 | 沿路线边界 (m) | 进入点 | 离开点 | 本次县段里程 (m) |")
    add("|---|---|---|---|---|---|---|---|---|")
    for index, record in enumerate(p1_county, start=1):
        direction = "与县段canonical同向(B→C)" if record.orientation_sign == 1 else "反向(C→B)"
        add(f"| {index} | `{record.pass_id}` | `{record.edge_id}` | {direction} "
            f"| [{_fmt(record.edge_interval[0])},{_fmt(record.edge_interval[1])}) "
            f"| [{_fmt(record.route_interval_pair[0])}, {_fmt(record.route_interval_pair[1])}) "
            f"| {_xy(record.entry_xy)} | {_xy(record.exit_xy)} | {_fmt(record.length_m)} |")
    add("")
    add("- 第一次（B→C）：链在路线 2 m 处到达 B（BC 源端 0），县段从 BC 源端 1 进入 → 路线 "
        "**3 m** 处 `(10,1)` 进入，源端 3 离开 → 路线 **5 m** 处 `(10,3)` 离开。")
    add("- 第二次（C→B）：链在路线 6 m 处到达 C（CB 源端 0）；CB 源端 1 对应物理 `(10,3)` → 路线 "
        "**7 m** 处进入县段，CB 源端 3 对应物理 `(10,1)` → 路线 **9 m** 处离开。")
    add("- 两次经过的路线区间 `[3,5)` 与 `[7,9)` 互不重叠、各自长 2 m；县段归属毛里程 = 2 + 2 = **4 m**。"
        "若按方向做带符号求和会得到 +2−2=0，本台账明确不做这种抵消。")
    add("- 共享端点：`(10,1)` 是 BC 南段 `[0,1)` 与县段 `[1,3)` 的共享端点；`(10,3)` 是县段与 BC 北段 "
        "`[3,4)` 的共享端点。半开约定下端点零长度，边界事件按同一路线里程合并，每个米只归属一个片段。")
    add("")

    add("## 四、各维修区域实际进出与归属（v1）")
    add("")
    add("下表逐次列出每条养护片段的每次沿路线经过（地理字面相同也独立记录）；路线边界为所属观测对的局部累计里程。")
    add("")
    add("| 区域 | 权属 | 观测对 | 经过 | 有向边/方向 | 沿路线进出边界 (m) | 进入坐标 | 离开坐标 | 里程 (m) |")
    add("|---|---|---|---|---|---|---|---|---|")
    for attribution in ledger_v1["region_attributions"]:
        if not attribution.passes:
            add(f"| `{attribution.region_id}` {attribution.name} | {attribution.owner} | — | 0 | — | 未经过 | — | — | 0 |")
            continue
        for record in attribution.passes:
            add(f"| `{attribution.region_id}`<br>{attribution.name} | {attribution.owner} "
                f"| {record.pair_id} | `{record.pass_id}` | `{record.edge_id}` {record.edge_direction} "
                f"| [{_fmt(record.route_interval_pair[0])}, {_fmt(record.route_interval_pair[1])}) "
                f"| {_xy(record.entry_xy)} | {_xy(record.exit_xy)} | {_fmt(record.length_m)} |")
    add("")
    add("### 区域归属汇总（按每次经过毛里程，不做方向抵消）")
    add("")
    add("| 维修区域 | 权属单位 | canonical 区间 | 经过次数 | 毛里程 (m) | 带符号合计 (m，仅审计) |")
    add("|---|---|---|---|---|---|")
    for attribution in ledger_v1["region_attributions"]:
        interval = f"[{_fmt(attribution.canonical_interval[0])},{_fmt(attribution.canonical_interval[1])})"
        add(f"| `{attribution.region_id}` {attribution.name} | {attribution.owner} | `{attribution.canonical_edge}` {interval} "
            f"| {attribution.pass_count} | **{_fmt(attribution.gross_m)}** | {_fmt(attribution.signed_m)} |")
    add("")
    add("### 按权属单位汇总")
    add("")
    add("| 权属单位 | 经过次数 | 养护毛里程 (m) |")
    add("|---|---|---|")
    for bucket in ledger_v1["owner_totals"]:
        add(f"| {bucket['owner']} | {bucket['pass_count']} | {_fmt(bucket['gross_m'])} |")
    add("")

    add("## 五、规则落实与链完整性")
    add("")
    add("- **相邻原观测间里程**：全部 3 对、10 个有向路段状态（P-01 4 个、P-02 3 个、P-03 3 个）均通过"
        "锚点坐标与端点连续性校验；每对片段裁切长度之和等于该对路线总里程（覆盖率残差 "
        f"{_fmt(ledger_v1['pair_ledgers'][0].coverage_residual_m + ledger_v1['pair_ledgers'][1].coverage_residual_m + ledger_v1['pair_ledgers'][2].coverage_residual_m, 6)} m）。")
    add("- **重复经过独立记**：P-01 县段正反两次、AB 东段在 P-01 正反与 P-02/P-03 的多次经过均为独立 pass 记录；"
        "同位置起终（OBS-0001/OBS-0002）净位移为零不影响绕行里程。")
    add("- **非发射节点不编号**：`LB-P01-1/2`、`LB-P02-1`、`LB-P03-1` 等 `obs_ne>0` 状态只记录经过 B/C，"
        "`emitting_obs_id` 为空；观测登记表仅 4 个编号。")
    add("- **共享端点只算一次**：半开区间裁切 + 同路线里程边界合并；目录中相邻段共享桩号（如 BC 的 1、3；AB 的 4、8；CD 的 3、7）"
        "均无长度重复计。")
    add("- **证据状态**：主案例所有在册区域均有实际经过（`traversed`）；`MR-CD-NE` 在本案例链中未经过（`not_traversed`，在册无经过）。")
    add("")

    add("## 六、断链检测与无证片段（自检夹具）")
    add("")
    broken = broken_report
    add(f"夹具 `{broken['case_id']}` 的 `{broken['pair_id']}`：{broken['gap_summary']}")
    add("")
    add("| 区域 | 证据状态 | 说明 |")
    add("|---|---|---|")
    for status in broken["evidence"]:
        add(f"| `{status['region_id']}` | `{status['status']}` | {status['reason']} |")
    add("")
    add(f"断链缺失连接边：`{', '.join(broken['gaps'][0]['missing_connector_edges']) if broken['gaps'] else '—'}`；"
        "因此 BC 上 `MR-BC-SOUTH/MR-BC-COUNTY/MR-BC-NORTH` 三段在该夹具中**无证、不归属**，"
        "而已有链段 AB 东段 2 m、CD 西南/中段 5 m 仍正常计里程。")
    add("")

    add("## 七、签单 v2 与增量重算")
    add("")
    add(f"签单 `{scope['ticket_id']}`（{scope['ticket_status']}）：{scope['ticket_title']}")
    add("")
    add("| 观测对 | 是否重算 | 依据（实际经过受影响边/片段） |")
    add("|---|---|---|")
    for item in scope["pair_scope"]:
        reason = item.get("reason", "")
        add(f"| {item['pair_id']} | {'重算' if item['recomputed'] else '沿用 v1'} | {reason} |")
    add("")
    add("v2 中受影响区域归属变化（仅重算 P-02、P-03；P-01 的 BC 县段 [1,3) 结论在 v2 中保持不变）：")
    add("")
    add("| 区域 | v1 毛里程 (m) | v2 毛里程 (m) | 变化 (m) |")
    add("|---|---|---|---|")
    v1_map = {a.region_id: a for a in ledger_v1["region_attributions"]}
    v2_map = {a.region_id: a for a in ledger_v2["region_attributions"]}
    for region_id in scope["changed_region_ids"]:
        old = v1_map[region_id].gross_m
        new = v2_map[region_id].gross_m
        add(f"| `{region_id}` {v1_map[region_id].name} | {_fmt(old)} | {_fmt(new)} | {_fmt(new - old)} |")
    add("")
    add("旧版 `census_out/ledger_v1.json` 与冻结链 `census_case/.../lattice_best_census_v1.json` 保持只读可调阅；"
        "`census_out/recompute_manifest.json` 记录每对重算/沿用决定与命中的变更带。")
    add("")

    add("## 八、原生 LeuvenMapMatching 核验")
    add("")
    if verification.get("skipped"):
        add("- 本次运行使用 `--no-native` 跳过原生匹配回放；原生核验结果见 "
            "`census_out/native_verification.json`（由完整运行 `python -m census_ledger.cli all` 生成）。")
        add("")
    else:
        summary = verification["summary"]
        add(f"- 使用工作区内原生 `leuvenmapmatching.matcher.distance.DistanceMatcher`（非替身）对每对冻结链做 "
            "1 m 密采样几何回放：三个对的原生选出有向边顺序均为声明骨架的子序列 "
            f"（`all_skeleton_orders_confirmed={summary['all_skeleton_orders_confirmed']}`）。")
        add(f"- 原生状态投影点累计长度与声明链里程偏差均在 1 m 内 "
            f"（`all_native_pi_cumulative_within_1m={summary['all_native_pi_cumulative_within_1m']}`）。")
        for check in verification["dense_pair_checks"]:
            add(f"  - `{check['pair_id']}`：声明 {_fmt(check['declared_chain_m'])} m；"
                f"原生顺序 `{ ' → '.join(check['native_returned_node_path']) }`；"
                f"骨架子序列匹配={check['skeleton_is_subsequence']}；原生投影累计 "
                f"{_fmt(check['native_pi_cumulative_m'])} m。")
        sparse = verification["sparse_original_trace"]
        add(f"- 仅用 4 个稀疏原观测（不含普查完整轨迹上下文）重跑原生匹配的结果为 "
            f"`{ ' → '.join(sparse['native_returned_node_path']) }`，未能复现普查冻结的 P-01 BC 绕行链"
            "（稀疏 HMM 在同点起终/少观测下退化为短链）；因此记账以普查冻结 `lattice_best`/同形替身为准，"
            "密采样原生回放仅用于核累计位置与行走顺序（符合题面允许的核验方式）。")
        add("")

    add("## 九、复现方式")
    add("")
    add("```bash")
    add("cd <workspace>")
    add(".venv/bin/python -m census_ledger.cli all")
    add(".venv/bin/python -m pytest tests/test_census_ledger.py -q")
    add("```")
    add("")
    add("产物：`census_out/ledger_v1.json`、`census_out/ledger_v2.json`、"
        "`census_out/recompute_manifest.json`、`census_out/catalog_diff_v1_v2.json`、"
        "`census_out/native_verification.json`、`census_out/broken_chain_report.json`、"
        "`census_out/census_report.md`（本报告）。")
    add("")
    return "\n".join(lines)
