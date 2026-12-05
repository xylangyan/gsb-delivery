#!/usr/bin/env python3
"""Generate the GSB1109-PERSONAL-60049 batch reconciliation evidence.

Runs the real python-slugify modern pipeline through
``slugify.batch_review`` against ``tools/gsb60049_scenario.py``, asserts the
headline witnesses (hold conflict replay, wait switch, alpha/beta cycle,
minimum-cost safe plan), and writes:

* ``gsb60049_witnesses.json`` — machine-readable actual witnesses;
* ``GSB1109-PERSONAL-60049-ANSWER.md`` — the answer report.

Run from the repository root (or anywhere):

    .venv/bin/python tools/gsb60049_batch_report.py
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import slugify  # noqa: E402
from slugify.batch_review import (  # noqa: E402
    PlanChoice,
    analyze_selection,
    plan_release,
    repeat_application,
    shortest_conflict_replay,
)
from tools.gsb60049_scenario import (  # noqa: E402
    OLD_HOLD_CHOICES,
    ORIGINAL_CHEAPEST_CHOICES,
    STATION_LABELS,
    SWITCHED_HOLD_CHOICES,
    build_hold_pair_registry,
    build_registry,
)

JSON_PATH = REPO_ROOT / "gsb60049_witnesses.json"
MD_PATH = REPO_ROOT / "GSB1109-PERSONAL-60049-ANSWER.md"
CYCLE_REPEAT_PASSES = 8
SETTLE_REPEAT_PASSES = 6


def jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return {key: jsonable(item) for key, item in dataclasses.asdict(value).items()}
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(item) for item in value]
    if isinstance(value, frozenset):
        return sorted(value)
    return value


def choice_list(mapping: dict[str, str]) -> list[PlanChoice]:
    return [PlanChoice(item_id=item_id, config_id=config_id) for item_id, config_id in mapping.items()]


def build_evidence() -> tuple[dict[str, Any], dict[str, Any]]:
    registry = build_registry()
    pair_registry = build_hold_pair_registry()

    plan = plan_release(registry)
    plan_choice_map = {choice.item_id: choice.config_id for choice in plan.choices}

    old_pair_replay = shortest_conflict_replay(pair_registry, OLD_HOLD_CHOICES)
    switched_pair_analysis = analyze_selection(pair_registry, SWITCHED_HOLD_CHOICES)
    original_analysis = analyze_selection(registry, ORIGINAL_CHEAPEST_CHOICES)
    original_replay = shortest_conflict_replay(registry, ORIGINAL_CHEAPEST_CHOICES)

    alpha_cycle_config = registry.config("cfg-alpha-cycle")
    alpha_settle_config = registry.config("cfg-alpha-settle")
    alpha_cycle_repeats = repeat_application("alpha", alpha_cycle_config, CYCLE_REPEAT_PASSES)
    alpha_settle_repeats = repeat_application("alpha", alpha_settle_config, SETTLE_REPEAT_PASSES)

    released_config_ids = set(plan_choice_map.values())
    evidence: dict[str, Any] = {
        "question_id": registry.question_id,
        "generator": "tools/gsb60049_batch_report.py",
        "slugify_version": getattr(slugify, "__version__", "unknown"),
        "python_version": sys.version.split()[0],
        "pipeline": "slugify.slugify(algorithm='modern') with recorded config knobs",
        "stations": [
            {"id": station_id, "label": STATION_LABELS.get(station_id, station_id)}
            for station_id in registry.stations
        ],
        "signed_aliases": sorted(registry.signed_aliases),
        "configs": [
            {
                "config_id": config.config_id,
                "title": config.title,
                "replacements": [list(rule) for rule in config.replacements],
                "stopwords": list(config.stopwords),
                "max_length": config.max_length,
                "replacement_stage": config.replacement_stage,
                "separator": config.separator,
                "license_cost": config.license_cost,
                "released_in_winning_plan": config.config_id in released_config_ids,
            }
            for config in registry.configs.values()
        ],
        "items": [
            {
                "item_id": item.item_id,
                "title": item.title,
                "initial": item.initial,
                "station": item.station,
                "station_label": STATION_LABELS.get(item.station, item.station),
                "approved_config_ids": list(item.option_config_ids),
                "winning_config_id": plan_choice_map[item.item_id],
            }
            for item in registry.items
        ],
        "winning_plan": {
            "choices": [dataclasses.asdict(choice) for choice in plan.choices],
            "cost_distinct_configs": plan.cost_distinct,
            "cost_per_archive_use": plan.cost_per_use,
            "distinct_config_ids": list(plan.distinct_config_ids),
            "assignments_evaluated": plan.assignments_evaluated,
            "safe_under_all_interleavings": plan.analysis.safe,
            "traces": [dataclasses.asdict(trace) for trace in plan.analysis.traces],
            "occupancy_hits": [dataclasses.asdict(hit) for hit in plan.analysis.hits],
        },
        "headline_hold_conflict_replay_old_transit": (
            dataclasses.asdict(old_pair_replay) if old_pair_replay is not None else None
        ),
        "switched_wait_pair": {
            "choices": SWITCHED_HOLD_CHOICES,
            "safe_under_all_interleavings": switched_pair_analysis.safe,
            "min_conflict_depth": switched_pair_analysis.min_conflict_depth,
            "traces": [dataclasses.asdict(trace) for trace in switched_pair_analysis.traces],
        },
        "alpha_beta_cycle": {
            "item_id": "A-ALPHA",
            "cycle_config_id": "cfg-alpha-cycle",
            "cycle_nodes": ["alpha", "beta"],
            "repeated_outputs": list(alpha_cycle_repeats),
            "stable_config_id": "cfg-alpha-settle",
            "stable_repeated_outputs": list(alpha_settle_repeats),
            "winning_config_id": plan_choice_map["A-ALPHA"],
        },
        "original_cheapest_assignment_diagnosis": {
            "choices": ORIGINAL_CHEAPEST_CHOICES,
            "cost_distinct_configs": sum(
                registry.configs[cid].license_cost
                for cid in sorted(set(ORIGINAL_CHEAPEST_CHOICES.values()))
            ),
            "safe": original_analysis.safe,
            "chains_stable": original_analysis.chains_stable,
            "min_conflict_depth": original_analysis.min_conflict_depth,
            "hits": [dataclasses.asdict(hit) for hit in original_analysis.hits],
            "traces": [dataclasses.asdict(trace) for trace in original_analysis.traces],
            "unstable_traces": [
                dataclasses.asdict(trace)
                for trace in original_analysis.traces
                if trace.status != "stable"
            ],
            "shortest_replay": (
                dataclasses.asdict(original_replay) if original_replay is not None else None
            ),
        },
        "planning_efficiency": {
            "selection_verification": "pairwise chain node-set intersection + signed-alias set membership; no workstation permutation enumeration",
            "replay_algorithm": "memoized BFS over joint position tuples; interleavings reaching the same tuple are merged",
            "headline_replay_states_explored": (
                old_pair_replay.states_explored if old_pair_replay is not None else 0
            ),
            "assignments_evaluated": plan.assignments_evaluated,
            "registered_config_records": len(registry.configs),
            "registered_items": len(registry.items),
            "gsb_prefix_items": sum(
                1 for item in registry.items if item.initial.startswith("gsb-")
            ),
        },
    }
    return evidence, {"plan": plan, "old_replay": old_pair_replay}


def self_check(evidence: dict[str, Any]) -> None:
    plan = evidence["winning_plan"]
    assert plan["safe_under_all_interleavings"] is True
    assert plan["cost_distinct_configs"] == 14, plan["cost_distinct_configs"]
    stable = {trace["item_id"]: trace["stable_name"] for trace in plan["traces"]}
    assert stable == {
        "A-GREEN": "green",
        "A-BLUE": "blue",
        "A-ALPHA": "omega",
        "A-CORAL": "coral",
        "A-DUNE": "dune",
        "A-EMERALD": "emerald",
        "A-HARBOR": "harbor",
        "A-MIST-1": "mist-one",
        "A-MIST-2": "mist",
        "A-FROST": "frost",
    }, stable

    replay = evidence["headline_hold_conflict_replay_old_transit"]
    assert replay is not None
    assert replay["depth"] == 2
    assert replay["hit"]["kind"] == "pair" and replay["hit"]["name"] == "hold"
    assert [step["item_id"] for step in replay["steps"]] == ["A-GREEN", "A-BLUE"]
    assert [step["target"] for step in replay["steps"]] == ["hold", "hold"]
    assert [step["station"] for step in replay["steps"]] == ["WS-1", "WS-2"]
    assert replay["steps"][1]["collision"] is True

    switched = evidence["switched_wait_pair"]
    assert switched["safe_under_all_interleavings"] is True
    wait_trace = next(t for t in switched["traces"] if t["item_id"] == "A-BLUE")
    assert list(wait_trace["nodes"]) == ["gsb-b2-blue", "wait", "blue"]

    cycle = evidence["alpha_beta_cycle"]
    assert cycle["repeated_outputs"][:4] == ["beta", "alpha", "beta", "alpha"]
    assert cycle["stable_repeated_outputs"] == ["omega"] * SETTLE_REPEAT_PASSES

    diagnosis = evidence["original_cheapest_assignment_diagnosis"]
    assert diagnosis["safe"] is False
    assert diagnosis["chains_stable"] is False
    hit_names = {(hit["kind"], hit["name"]) for hit in diagnosis["hits"]}
    assert ("alias", "signed-harbor") in hit_names
    assert ("pair", "hold") in hit_names
    assert ("pair", "mist") in hit_names


def render_markdown(evidence: dict[str, Any]) -> str:
    plan = evidence["winning_plan"]
    replay = evidence["headline_hold_conflict_replay_old_transit"]
    switched = evidence["switched_wait_pair"]
    cycle = evidence["alpha_beta_cycle"]
    diagnosis = evidence["original_cheapest_assignment_diagnosis"]
    eff = evidence["planning_efficiency"]

    def station_label(station_id: str) -> str:
        return STATION_LABELS.get(station_id, station_id)

    lines: list[str] = []
    add = lines.append

    add("# GSB1109-PERSONAL-60049 批核放行核验报告")
    add("")
    add(f"- 问题编号：`{evidence['question_id']}`")
    add(f"- 运行管线：`{evidence['pipeline']}`（python-slugify {evidence['slugify_version']}，Python {evidence['python_version']}）")
    add("- 所有路径与见证均由 `tools/gsb60049_batch_report.py` 调用真实 `slugify` 现代管线生成，机器可读证据见 `gsb60049_witnesses.json`。")
    add("- 普通 `slugify()` 默认入口与未启用批核的用法保持不变；批核规划是 `slugify.batch_review` 的显式可选层。")
    add("")

    add("## 一、结论：可共同放行的最低许可成本方案")
    add("")
    add(f"在 {eff['registered_items']} 件档案、{eff['registered_config_records']} 条登记配置记录中，规划器枚举了 "
        f"{plan['assignments_evaluated']} 个“每件选一条批准配置”的组合，按**去重后的配置许可成本**（同一配置记录被多件复用时只付一次许可）取最低可行集：")
    add("")
    add(f"- 选定方案许可成本：**{plan['cost_distinct_configs']}**（按件计成本为 {plan['cost_per_archive_use']}）")
    add(f"- 任意工位交错顺序下均无占用冲突、无已签别名占用、每件都到达真稳定名：**是**（`safe={plan['safe_under_all_interleavings']}`）")
    add(f"- 选定的去重配置：{', '.join(f'`{cid}`' for cid in plan['distinct_config_ids'])}")
    add("")
    add("| 档案 | 实际初始短名 | 工位 | 选定原批准配置 | 真稳定名（真实重复核对） | 链上实际名称 |")
    add("|---|---|---|---|---|---|")
    trace_by_item = {trace["item_id"]: trace for trace in plan["traces"]}
    for item in evidence["items"]:
        trace = trace_by_item[item["item_id"]]
        chain = " → ".join(f"`{name}`" for name in trace["nodes"])
        add(
            f"| `{item['item_id']}` | `{item['initial']}` | {station_label(item['station'])} "
            f"| `{item['winning_config_id']}` | **`{trace['stable_name']}`** | {chain} |"
        )
    add("")
    add("关键决策：`A-BLUE` 放弃仍走旧中转 `hold` 的 `cfg-blue-hold`（成本 1，但与 `A-GREEN` 在 `hold` 相撞），"
        "改用已登记的后批批准 `cfg-blue-wait`（成本 3，中转名 `wait`）；`A-ALPHA` 放弃 alpha↔beta 循环配置，"
        "改用稳定的 `cfg-alpha-settle`；`A-HARBOR` 改用不碰已签别名 `signed-harbor` 的直达配置；"
        "`A-MIST-1` 改用 `cfg-mist-distinct`，避开与 `A-MIST-2` 共用终名 `mist`。")
    add("")

    add("## 二、可用的原批准配置（接件台登记的真实参数）")
    add("")
    add("配置参数即真实传入 `slugify(algorithm='modern', ...)` 的 `replacements`（有序字面量规则）、`stopwords` 与正长度上限 `max_length`；"
        "链上动作均使用 `replacement_stage='post'`（清理与停词之后执行替换，规则按登记顺序逐条生效）。")
    add("")
    add("| 配置 ID | 许可成本 | 停词 | max_length | 实际字符串替换（按顺序） | 本批用途 |")
    add("|---|---|---|---|---|---|")
    for config in evidence["configs"]:
        rules = "；".join(f"`{old}`→`{new}`" for old, new in config["replacements"]) or "（无）"
        stops = ", ".join(f"`{word}`" for word in config["stopwords"]) or "（无）"
        role = "✅ 入选放行方案" if config["released_in_winning_plan"] else "⛔ 仅作冲突/循环见证，未入选"
        add(f"| `{config['config_id']}` | {config['license_cost']} | {stops} | {config['max_length']} "
            f"| {rules} | {role} |")
    add("")
    add(f"已签别名（永久占用，任何链节点都不得落入）：{', '.join(f'`{name}`' for name in evidence['signed_aliases'])}。")
    add("")
    frost_trace = trace_by_item["A-FROST"]
    add(f"正长度上限不是装饰：`cfg-frost-stop` 的替换先把 `frosting` 写成 `frosting-winter`，"
        f"`max_length=5` 的现代硬切在第一次真实核对时截出 `{frost_trace['calls'][0]['output']}`"
        "（同一调用把上限置 0 会得到 `frosting-winter`）；第二次核对 `frost` 保持不变，真稳定名为 "
        f"**`{frost_trace['stable_name']}`**。")
    add("")

    add("## 三、两件经过中转名 `hold` 再分别到 `green`、`blue` 的小件")
    add("")
    add("以下每条边都是一次真实的 `slugify` 核对调用；同一份选定配置从初始名一直用到稳定。")
    add("")
    green_trace = next(t for t in plan["traces"] if t["item_id"] == "A-GREEN")
    blue_old_trace = next(
        t for t in evidence["headline_hold_conflict_replay_old_transit"]["steps"] and [] or []
    ) if False else None
    add("### 3.1 `A-GREEN`（工位一，`cfg-green-hold`）")
    add("")
    for call in green_trace["calls"]:
        add(f"- 第 {call['step'] + 1} 次核对：`{call['source']}` —slugify→ `{call['output']}`")
    add("")
    add(f"稳定判定：再次核对 `{green_trace['stable_name']}` 仍得 `{green_trace['stable_name']}`，真稳定名为 **`{green_trace['stable_name']}`**。")
    add("")
    add("### 3.2 `A-BLUE` 旧中转方案（工位二，`cfg-blue-hold`）")
    add("")
    blue_old_trace = next(
        trace
        for trace in diagnosis["traces"]
        if trace["item_id"] == "A-BLUE" and trace["config_id"] == "cfg-blue-hold"
    )
    add("该配置的真实核对链（逐次真实 `slugify` 调用）：")
    add("")
    for call in blue_old_trace["calls"]:
        add(f"- 第 {call['step'] + 1} 次核对：`{call['source']}` —slugify→ `{call['output']}`")
    add("")
    add(f"固定点确认：再核 `{blue_old_trace['stable_name']}` 仍为 `{blue_old_trace['stable_name']}`，"
        f"旧方案下真稳定名也是 **`{blue_old_trace['stable_name']}`**；问题只在中转名 `hold` 的并发占用。")
    add("")

    add("## 四、仍选旧中转 `hold` 方案的两个工位最短冲突重放")
    add("")
    assert replay is not None
    add(f"对仅含两件的工位范围注册表做带记忆 BFS（状态为各件当前链位置；到达同一位置元组的不同交错只算一个状态），"
        f"最短冲突长度为 **{replay['depth']} 步**；带记忆 BFS 只访问并合并了 {replay['states_explored']} 个联合位置状态（含命中态），"
        "同一位置元组的不同工位先后不重复铺开：")
    add("")
    add("| 步 | 工位 | 档案 | 配置 | 本次核对（真实输出） | 步后占用（档案→短名） | 冲突 |")
    add("|---|---|---|---|---|---|---|")
    for step in replay["steps"]:
        occupied = ", ".join(f"{item}→`{name}`" for item, name in step["occupied_after"])
        clash = "❌ " + step["collision_detail"] if step["collision"] else "—"
        add(f"| {step['order']} | {station_label(step['station'])} | `{step['item_id']}` "
            f"| `{step['config_id']}` | `{step['source']}` → `{step['target']}` | {occupied} | {clash} |")
    add("")
    add(f"冲突本质：第 1 步后工位一的 `A-GREEN` 停在中转名 `hold`（允许等在中间一步）；第 2 步工位二的 `A-BLUE` "
        f"把 `gsb-b2-blue` 也核成 `hold`，两个同时办理的件占用同一短名。该重放长度 {replay['depth']} 已由"
        "成对链节点索引和 `depth = node_index_a + node_index_b` 的最短深度交叉验证，不存在更短的冲突次序。")
    add("")

    add("## 五、后一件改用另一中转名 `wait` 后的共同放行")
    add("")
    wait_trace = next(t for t in switched["traces"] if t["item_id"] == "A-BLUE")
    wait_chain = " → ".join(f"`{name}`" for name in wait_trace["nodes"])
    add(f"`A-BLUE` 改选已登记的 `cfg-blue-wait`（规则 `wait`→`blue`、`b2-blue`→`wait`，停词 `gsb`，max_length=32，成本 3）后，"
        f"真实链为：{wait_chain}。")
    add("")
    add(f"对两件做任意交错顺序的全状态可达性核验：`safe={switched['safe_under_all_interleavings']}`，"
        f"最短冲突深度 = {switched['min_conflict_depth']}（`None` 表示链节点集两两不交）。"
        "`A-GREEN` 链占用 `gsb-g7-green/hold/green`，`A-BLUE` 新链占用 `gsb-b2-blue/wait/blue`，"
        "加上各自初始名，集合完全不相交；两件可在两个工位交错办理、任一步等待，都能各自到达 `green` 与 `blue`。")
    add("")

    add("## 六、同件 `alpha → beta → alpha` 的真实合法循环")
    add("")
    add(f"`A-ALPHA` 的原批准 `cfg-alpha-cycle` 用三条有序后置替换实现真实二循环（占位编码 `be7a` 防止同一次调用内规则串联消解）：")
    add("")
    add("```text")
    add("replacements = [('alpha', 'be7a'), ('beta', 'alpha'), ('be7a', 'beta')]")
    add("stopwords = ()  max_length = 32  replacement_stage = 'post'")
    add("```")
    add("")
    add(f"从实际初始短名 `alpha` 起重复**这一个**配置 {CYCLE_REPEAT_PASSES} 次的真实输出：")
    add("")
    add("`" + "` → `".join(cycle["repeated_outputs"]) + "`")
    add("")
    add("即 `alpha → beta → alpha → beta …`，链检测在第 2 次调用后回到首节点，登记为 `status='cycle'`、`cycle_nodes=('alpha','beta')`："
        "这是 python-slugify 真实可复现的合法配置循环，但该件永远到不了稳定名，不能进入放行集。")
    add("")
    add(f"对同件的另一个单独配置 `cfg-alpha-settle`（`[('alpha','omega')]`，max_length=24）重复 {SETTLE_REPEAT_PASSES} 次的真实输出：")
    add("")
    add("`" + "` → `".join(cycle["stable_repeated_outputs"]) + "`")
    add("")
    add("一次即到 `omega` 且后续核对保持固定点；规划器为 `A-ALPHA` 选定该配置，真稳定名为 **`omega`**。")
    add("")

    add("## 七、整批规划对重复配置、相同前缀与各类占用的处理")
    add("")
    add(f"- **配置重复使用**：`cfg-gsb-color` 一条记录同时被 `A-CORAL`/`A-DUNE`/`A-EMERALD` 引用（规则内含三条 `代码-词→词` 映射），"
        "`cfg-mist-shared` 被 `A-MIST-1`/`A-MIST-2` 引用；成本按去重配置记录计，复用不重复付许可。")
    add(f"- **大量相同短名前缀**：{eff['gsb_prefix_items']} 件初始名共享 `gsb-` 前缀并由各自配置的停词 `gsb` 统一剥除；"
        "占用判定比较的是每次核对后的**完整短名**，前缀相同不构成冲突，完整名相同才构成占用。")
    add("- **已签别名**：`A-HARBOR` 的旧批准第一跳落到 `signed-harbor`（在 `signed_aliases` 中），分析器在深度 1 即判别名占用，"
        "故该配置不可选；最短别名重放为 1 步：工位二 `A-HARBOR`：`gsb-h8-harbor` → `signed-harbor`（撞已签别名）。")
    add("- **相同最终名仍算占用**：`A-MIST-1` 与 `A-MIST-2` 共用 `cfg-mist-shared` 时都稳定到同一终名 `mist`；"
        "任意交错下二者可同时停在 `mist`，判 pair 冲突（最短深度 2）。")
    add("- **没离开的初名仍算占用**：每个链的节点 0 就是实际初始名并参与两两相交；若某配置使初名成为固定点，该初名始终被此件占用，"
        "其他件链上落入同名即冲突（单元测试 `tests/test_batch_review.py` 有专门构造）。")
    add("")
    add("### 7.1 未切换的“每件取最便宜原批准”方案诊断")
    add("")
    add(f"该原始组合去重许可成本仅 {diagnosis['cost_distinct_configs']}，但 `safe={diagnosis['safe']}`、`chains_stable={diagnosis['chains_stable']}`，"
        "全部阻断项（按最短深度排序）：")
    add("")
    add("| 阻断 | 名称 | 最短深度（核对步数） | 涉及档案/链位置 |")
    add("|---|---|---|---|")
    for hit in diagnosis["hits"]:
        parties = f"{hit['item_id_a']}@node{hit['node_index_a']}"
        if hit["item_id_b"] is not None:
            parties += f" 与 {hit['item_id_b']}@node{hit['node_index_b']}"
        add(f"| {hit['kind']} | `{hit['name']}` | {hit['depth']} | {parties} |")
    for trace in diagnosis["unstable_traces"]:
        add(f"| cycle | `{'-'.join(trace['cycle_nodes'])}` | — | `{trace['item_id']}` 的 `{trace['config_id']}` 永不稳定 |")
    add("")
    add("因此最低成本可行集不是“全部最便宜原批准”，而是第一节的成本 14 方案；其中蓝档改 `wait`、alpha 改稳定配置、"
        "港档改直达、雾一改分流，每一处切换都对应上面一个具体的最短实际见证。")
    add("")
    add("### 7.2 不铺开工位次序的规划方式")
    add("")
    add("- 可行性判定：每件×每配置的确定性链只计算一次并缓存；安全条件化为“所有链节点集合两两不交且不含已签别名”的集合判定，"
        "因为任意链位置组合都可由交错执行+中途等待到达。规划器只枚举 `∏ 选项数` 个配置组合（本批 16 个），不枚举各件之间的工位排列。")
    add("- 最短冲突见证：仅对被诊断的方案做一次联合位置状态 BFS，访问状态数即合并后的位置元组数（头条 hold 重放为 "
        f"{eff['headline_replay_states_explored']} 个状态、2 步），同一位置元组的不同先后次序只保留一个。")
    add("")

    add("## 八、复现与回归")
    add("")
    add("```bash")
    add("# 重新生成 JSON 证据与本报告（含关键见证自检）")
    add(".venv/bin/python tools/gsb60049_batch_report.py")
    add("")
    add("# 批核规划器与本场景的回归测试（真实 slugify 调用）")
    add(".venv/bin/python -m pytest tests/test_batch_review.py -q")
    add("")
    add("# 原有冻结 legacy 套件与现代管线测试保持通过")
    add(".venv/bin/python -m pytest tests/ -q")
    add("```")
    add("")
    add("新增代码：`slugify/batch_review.py`（可选批核规划层，仅以 `algorithm='modern'` 调用公共入口）、"
        "`tools/gsb60049_scenario.py`（GSB1109-PERSONAL-60049 登记数据）、"
        "`tools/gsb60049_batch_report.py`（证据/报告生成与自检）、`tests/test_batch_review.py`。"
        "`slugify()` 默认仍为 `algorithm='legacy'`，未启用批核的既有调用路径不变。")
    add("")
    return "\n".join(lines) + "\n"


def main() -> int:
    evidence, _objects = build_evidence()
    self_check(evidence)

    JSON_PATH.write_text(json.dumps(jsonable(evidence), ensure_ascii=False, indent=2, sort_keys=False) + "\n",
                         encoding="utf-8")
    markdown = render_markdown(evidence)
    MD_PATH.write_text(markdown, encoding="utf-8")

    print(f"wrote {JSON_PATH.relative_to(REPO_ROOT)}")
    print(f"wrote {MD_PATH.relative_to(REPO_ROOT)}")
    plan = evidence["winning_plan"]
    print(f"winning plan cost={plan['cost_distinct_configs']} "
          f"safe={plan['safe_under_all_interleavings']} assignments={plan['assignments_evaluated']}")
    replay = evidence["headline_hold_conflict_replay_old_transit"]
    print(f"old hold conflict replay: depth={replay['depth']} "
          f"steps={[(s['station'], s['item_id'], s['target']) for s in replay['steps']]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
