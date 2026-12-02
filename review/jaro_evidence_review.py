#!/usr/bin/env python3
"""Jaro 原位置证据复核工具（GSB1109-PERSONAL-43916）。

口径完全沿用本仓库 textdistance 的纯 Python Jaro
（textdistance/algorithms/edit_based.py 中 JaroWinkler.__call__，
Jaro 仅以 winklerize=False 复用同一实现）：

  * 窗宽 search_range = max(len(s1), len(s2)) // 2 - 1，小于 0 取 0；
    位置 i(左) 与 j(右) 可配当且仅当字符相等且 |i-j| <= search_range。
  * 配对约束：每个位置至多使用一次。
  * 换位计数：按左序列原位置遍历已配位，用游标 k 依次取右序列下一个
    已配位逐字比较，得到失配原始数 mism，再按库内写法整数折半
    trans_count = mism // 2。
  * 分数（Fraction 精确口径）：
        score = (m/n1 + m/n2 + (m - t)/m) / 3

工作流：先校验扫描日志的原位置证据（必配 / 禁配）并单列矛盾；
在证据约束下求最大配对数 M；枚举全部 M 对方案，计算每个方案的
真实 Jaro 分数，给出可达最低 / 最高分及两端全部实配清单；
另用 textdistance.Jaro(external=False) 的普通贪心打分作为对照。

用法：
    .venv/bin/python review/jaro_evidence_review.py selftest
    .venv/bin/python review/jaro_evidence_review.py demo --write review/REPORT.md
    .venv/bin/python review/jaro_evidence_review.py analyze \
        --left AABA --right ABAB --require 2:1 --require 3:2
位置对均为零基编号，格式 ``左位:右位``。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import textdistance  # noqa: E402

MERGE_LINE = Fraction(4, 5)  # 本批合并线 0.8


# ---------------------------------------------------------------- 原库口径
def jaro_window(n_left: int, n_right: int) -> int:
    """与 edit_based.py:339-342 的 search_range 完全一致。"""
    search_range = max(n_left, n_right) // 2 - 1
    return max(search_range, 0)


@dataclass(frozen=True)
class MatchScore:
    score: Fraction
    pairs: tuple[tuple[int, int], ...]  # 按左位置排序的实配清单
    matched: int
    mismatches: int       # 两侧按原位置排列的已配字符逐秩失配原始数
    transpositions: int   # 沿用库内整数计数：mismatches // 2
    left_order: str       # 左侧已配字符按原位置排列
    right_order: str      # 右侧已配字符按原位置排列


def score_pairs(left: str, right: str, pairs: Iterable[tuple[int, int]]) -> MatchScore:
    """按原库 Jaro 的整数换位口径为一份具体配对方案打分。"""
    pairs = tuple(sorted(pairs))
    matched = len(pairs)
    if matched == 0:
        return MatchScore(Fraction(0, 1), (), 0, 0, 0, "", "")

    n_left, n_right = len(left), len(right)
    s1_flags = [False] * n_left
    s2_flags = [False] * n_right
    for i, j in pairs:
        s1_flags[i] = True
        s2_flags[j] = True

    # 与 edit_based.py:363-372 的 k 游标循环同构：
    # 左已配位按 i 升序，右已配位按 j 升序逐秩对齐比较。
    k = 0
    mismatches = 0
    left_chars: list[str] = []
    right_chars: list[str] = []
    for i, s1_matched in enumerate(s1_flags):
        if not s1_matched:
            continue
        j = -1
        for candidate in range(k, n_right):
            if s2_flags[candidate]:
                j = candidate
                k = candidate + 1
                break
        if j < 0:  # 两侧配对数相同，理论不可达
            raise RuntimeError("matched positions on two sides disagree")
        left_chars.append(left[i])
        right_chars.append(right[j])
        if left[i] != right[j]:
            mismatches += 1

    transpositions = mismatches // 2
    score = (
        Fraction(matched, n_left)
        + Fraction(matched, n_right)
        + Fraction(matched - transpositions, matched)
    ) / 3
    return MatchScore(
        score=score,
        pairs=pairs,
        matched=matched,
        mismatches=mismatches,
        transpositions=transpositions,
        left_order="".join(left_chars),
        right_order="".join(right_chars),
    )


def replay_rows(left: str, right: str, pairs: Iterable[tuple[int, int]]):
    """返回端点逐字符重放行：秩、左位/字符、右位/字符、是否相同。"""
    pairs = tuple(pairs)
    left_positions = sorted(i for i, _ in pairs)
    right_positions = sorted(j for _, j in pairs)
    rows = []
    for rank, (i, j) in enumerate(zip(left_positions, right_positions), start=1):
        rows.append(
            {
                "rank": rank,
                "left_pos": i,
                "left_ch": left[i],
                "right_pos": j,
                "right_ch": right[j],
                "equal": left[i] == right[j],
            }
        )
    return rows


def library_plain_jaro(left: str, right: str) -> float:
    """仓库 Jaro 的普通打分对照；external=False 强制纯 Python 实现。"""
    return float(textdistance.Jaro(external=False)(left, right))


def library_greedy_pairs(left: str, right: str) -> tuple[tuple[int, int], ...]:
    """复刻 edit_based.py:349-356 的贪心配对，供普通对照逐对重放。"""
    radius = jaro_window(len(left), len(right))
    s2_flags = [False] * len(right)
    pairs: list[tuple[int, int]] = []
    for i, ch in enumerate(left):
        low = max(0, i - radius)
        high = min(i + radius, len(right) - 1)
        for j in range(low, high + 1):
            if not s2_flags[j] and right[j] == ch:
                s2_flags[j] = True
                pairs.append((i, j))
                break
    return tuple(pairs)


# ---------------------------------------------------------------- 原位置证据
@dataclass(frozen=True)
class Evidence:
    required: tuple[tuple[int, int], ...] = ()  # 扫描日志指定的同次抄录对
    forbidden: tuple[tuple[int, int], ...] = ()  # 扫描日志排除的配对


@dataclass(frozen=True)
class Issue:
    severity: str  # "contradiction"（硬矛盾）或 "note"（提示）
    kind: str
    detail: str


def parse_pair(text: str) -> tuple[int, int]:
    cleaned = text.replace(" ", "")
    parts = cleaned.split(":")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"位置对应为 L:R（零基），收到 {text!r}")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"位置必须是整数，收到 {text!r}") from exc


def validate_evidence(left: str, right: str, evidence: Evidence):
    """校验证据；返回 (issues, 去重后的必配对)。硬矛盾单列于 issues。"""
    issues: list[Issue] = []
    radius = jaro_window(len(left), len(right))

    def check_bounds(pair: tuple[int, int], role: str) -> bool:
        i, j = pair
        ok = True
        if not 0 <= i < len(left):
            issues.append(Issue(
                "contradiction", "index-out-of-range",
                f"{role}左位置 {i} 超出 {left!r} 的零基范围 0..{len(left) - 1}"))
            ok = False
        if not 0 <= j < len(right):
            issues.append(Issue(
                "contradiction", "index-out-of-range",
                f"{role}右位置 {j} 超出 {right!r} 的零基范围 0..{len(right) - 1}"))
            ok = False
        return ok

    required = tuple(sorted(set(evidence.required)))
    if len(required) != len(evidence.required):
        issues.append(Issue("note", "duplicate-required", "必配证据存在重复，已去重"))

    for pair in required:
        if not check_bounds(pair, "必配"):
            continue
        i, j = pair
        if left[i] != right[j]:
            issues.append(Issue(
                "contradiction", "char-mismatch",
                f"必配 {i}:{j} 要求 {left[i]!r}（左位 {i}）与 "
                f"{right[j]!r}（右位 {j}）同字符，实际不等"))
        if abs(i - j) > radius:
            issues.append(Issue(
                "contradiction", "outside-window",
                f"必配 {i}:{j} 的位置差 {abs(i - j)} 超过现行窗宽 {radius}"
                f"（窗宽 = max({len(left)},{len(right)})//2-1）"))

    seen_left: dict[int, tuple[int, int]] = {}
    seen_right: dict[int, tuple[int, int]] = {}
    for pair in required:
        i, j = pair
        if i in seen_left:
            issues.append(Issue(
                "contradiction", "shared-left-position",
                f"必配 {seen_left[i][0]}:{seen_left[i][1]} 与 {i}:{j} "
                f"共用左位置 {i}，一个货签位置至多配一次"))
        else:
            seen_left[i] = pair
        if j in seen_right:
            issues.append(Issue(
                "contradiction", "shared-right-position",
                f"必配 {seen_right[j][0]}:{seen_right[j][1]} 与 {i}:{j} "
                f"共用右位置 {j}，一个货签位置至多配一次"))
        else:
            seen_right[j] = pair

    for pair in evidence.forbidden:
        check_bounds(pair, "禁配")

    for pair in sorted(set(required) & set(evidence.forbidden)):
        issues.append(Issue(
            "contradiction", "required-and-forbidden",
            f"位置对 {pair[0]}:{pair[1]} 同时被扫描日志指定为必配与排除"))

    return issues, required


# ---------------------------------------------------------------- 枚举最大方案
@dataclass
class Analysis:
    left: str
    right: str
    threshold: Fraction
    evidence: Evidence
    window: int
    issues: list[Issue]
    required: tuple[tuple[int, int], ...]
    feasible: bool
    max_pairs: int | None
    schemes: list[MatchScore]
    library_score: float
    library_detail: MatchScore
    nodes: int
    truncated: bool = False

    @property
    def contradictions(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "contradiction"]

    @property
    def min_score(self) -> Fraction | None:
        return self.schemes[0].score if self.schemes else None

    @property
    def max_score(self) -> Fraction | None:
        return self.schemes[-1].score if self.schemes else None

    def endpoint_schemes(self) -> tuple[list[MatchScore], list[MatchScore]]:
        if not self.schemes:
            return [], []
        low = self.min_score
        high = self.max_score
        return ([s for s in self.schemes if s.score == low],
                [s for s in self.schemes if s.score == high])


def build_edges(left: str, right: str, radius: int,
                forbidden: set[tuple[int, int]]) -> dict[int, list[int]]:
    """现行 Jaro 窗内、同字符、且未被证据排除的候选右位。"""
    edges: dict[int, list[int]] = {i: [] for i in range(len(left))}
    for i, ch in enumerate(left):
        low = max(0, i - radius)
        high = min(i + radius, len(right) - 1)
        for j in range(low, high + 1):
            if right[j] == ch and (i, j) not in forbidden:
                edges[i].append(j)
    return edges


def max_residual_additional(free_left: list[int], edges: dict[int, list[int]],
                            used_right: set[int]) -> int:
    """Kuhn 增广路求残余图最大匹配数（证据固定对已占用位置除外）。"""
    match_right: dict[int, int] = {}

    def augment(i: int, seen: set[int]) -> bool:
        for j in edges.get(i, ()):
            if j in used_right or j in seen:
                continue
            seen.add(j)
            if j not in match_right or augment(match_right[j], seen):
                match_right[j] = i
                return True
        return False

    count = 0
    for i in free_left:
        if augment(i, set()):
            count += 1
    return count


def analyze(left: str, right: str, evidence: Evidence | None = None,
            threshold: Fraction = MERGE_LINE, max_schemes: int = 200_000) -> Analysis:
    evidence = evidence or Evidence()
    radius = jaro_window(len(left), len(right))
    issues, required = validate_evidence(left, right, evidence)

    library_pairs = library_greedy_pairs(left, right)
    library_detail = score_pairs(left, right, library_pairs)
    library_score = library_plain_jaro(left, right)

    analysis = Analysis(
        left=left, right=right, threshold=threshold, evidence=evidence,
        window=radius, issues=issues, required=required, feasible=False,
        max_pairs=None, schemes=[], library_score=library_score,
        library_detail=library_detail, nodes=0,
    )

    if analysis.contradictions:
        return analysis

    forbidden = set(evidence.forbidden)
    used_left = {i for i, _ in required}
    used_right = {j for _, j in required}
    edges = build_edges(left, right, radius, forbidden)
    free_left = [i for i in range(len(left)) if i not in used_left]

    extra_max = max_residual_additional(free_left, edges, used_right)
    max_pairs = len(required) + extra_max
    analysis.max_pairs = max_pairs
    analysis.feasible = True

    schemes: list[MatchScore] = []
    chosen: list[tuple[int, int]] = []
    chosen_right: set[int] = set()
    nodes = 0
    truncated = False

    class EnumerationCapReached(Exception):
        pass

    def dfs(position: int) -> None:
        nonlocal nodes, truncated
        nodes += 1
        if len(schemes) >= max_schemes:
            truncated = True
            raise EnumerationCapReached
        if position == len(free_left):
            if len(required) + len(chosen) == max_pairs:
                pairs = tuple(sorted(required + tuple(chosen)))
                schemes.append(score_pairs(left, right, pairs))
            return

        i = free_left[position]
        remaining_left = len(free_left) - position
        if len(required) + len(chosen) + remaining_left < max_pairs:
            return  # 即使剩余左位全配也到不了 M，剪枝

        dfs(position + 1)  # 左位 i 不参与配对
        for j in edges[i]:
            if j in used_right or j in chosen_right:
                continue
            chosen.append((i, j))
            chosen_right.add(j)
            dfs(position + 1)
            chosen_right.remove(j)
            chosen.pop()

    try:
        dfs(0)
    except EnumerationCapReached:
        pass

    schemes.sort(key=lambda item: (item.score, item.pairs))
    analysis.schemes = schemes
    analysis.nodes = nodes
    analysis.truncated = truncated
    return analysis


# ---------------------------------------------------------------- 报告渲染
def frac_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def pair_list_text(left: str, right: str, pairs: Iterable[tuple[int, int]]) -> str:
    return "，".join(f"L{i}={left[i]}↔R{j}={right[j]}" for i, j in pairs)


def render_replay(left: str, right: str, scheme: MatchScore, heading: str) -> list[str]:
    lines = [f"**{heading}**", "",
             f"- 实配清单（零基）：{pair_list_text(left, right, scheme.pairs)}",
             f"- 左序已配字符（按左位升序）：`{scheme.left_order}`"
             f"（左位 {[i for i, _ in scheme.pairs]}）",
             f"- 右序已配字符（按右位升序）：`{scheme.right_order}`"
             f"（右位 {[j for _, j in scheme.pairs]}）",
             "",
             "逐秩重放库内 k 游标比较：",
 ""]
    lines.append("| 秩 | 左侧（原位置） | 右侧（原位置） | 比较 |")
    lines.append("| --- | --- | --- | --- |")
    for row in replay_rows(left, right, scheme.pairs):
        mark = "相同 ✓" if row["equal"] else "失配 ✗"
        lines.append(
            f"| {row['rank']} | L{row['left_pos']}=`{row['left_ch']}` "
            f"| R{row['right_pos']}=`{row['right_ch']}` | {mark} |")
    lines += [
        "",
        f"- 失配原始数 mism = {scheme.mismatches}；按库内整数计数 "
        f"t = {scheme.mismatches} // 2 = {scheme.transpositions}",
        f"- Jaro = (m/n₁ + m/n₂ + (m−t)/m) / 3 "
        f"= ({scheme.matched}/{len(left)} + {scheme.matched}/{len(right)} "
        f"+ ({scheme.matched}−{scheme.transpositions})/{scheme.matched}) / 3 "
        f"= `{frac_text(scheme.score)}` ≈ `{float(scheme.score):.6f}`",
        "",
    ]
    return lines


def render_issues(analysis: Analysis) -> list[str]:
    lines = ["**原位置证据校验**", ""]
    if not analysis.issues:
        lines.append("- 必配/禁配证据为空或全部合法：无越界、无字符不符、"
                     "无超出窗宽、无位置冲突、无必配与禁配重叠。")
        return lines
    for issue in analysis.issues:
        tag = "矛盾" if issue.severity == "contradiction" else "提示"
        lines.append(f"- [{tag}] `{issue.kind}`：{issue.detail}")
    return lines


def render_scenario(title: str, analysis: Analysis, *, with_edge_table: bool = True,
                    replay_extra: bool = True) -> str:
    left, right = analysis.left, analysis.right
    n1, n2 = len(left), len(right)
    low_schemes, high_schemes = analysis.endpoint_schemes()
    low = analysis.min_score
    high = analysis.max_score
    passed_low = low is not None and low >= analysis.threshold
    passed_high = high is not None and high >= analysis.threshold

    lines: list[str] = []
    lines += [f"## {title}", ""]
    lines += [
        f"- 左标签 `{left}`（长度 {n1}，位序 0..{n1 - 1}）；"
        f"右标签 `{right}`（长度 {n2}，位序 0..{n2 - 1}）",
        f"- 现行库窗宽 r = max({n1},{n2})//2 − 1 = **{analysis.window}**；"
        f"可配条件：同字符且 |i−j| ≤ {analysis.window}",
        f"- 本批合并线：**{frac_text(analysis.threshold)} = "
        f"{float(analysis.threshold):.1f}**（精确 Fraction 比较）",
        f"- 必配证据：{', '.join(f'{i}:{j}' for i, j in analysis.required) or '（无）'}"
        f"；禁配证据：{', '.join(f'{i}:{j}' for i, j in analysis.evidence.forbidden) or '（无）'}",
        "",
    ]
    lines += render_issues(analysis)
    lines.append("")

    lib = analysis.library_detail
    lines += [
        "**普通打分对照（仓库现行纯 Python Jaro，贪心单一配法）**",
        "",
        f"- `textdistance.Jaro(external=False)({left!r}, {right!r})` "
        f"= `{analysis.library_score:.10f}` = 分数口径 "
        f"`{frac_text(lib.score)}`（m={lib.matched}, t={lib.transpositions}）",
        f"- 库贪心实配：{pair_list_text(left, right, lib.pairs)}",
        f"- 其左序 `{lib.left_order}` / 右序 `{lib.right_order}`，"
        f"mism={lib.mismatches} → t={lib.transpositions}",
        "",
    ]

    if analysis.contradictions:
        lines += [
            "**结论：证据互相矛盾，不存在同时满足证据的配对方案，"
            "端点分数不可计算，须先由复核员修正扫描日志证据。**",
            "",
        ]
        return "\n".join(lines)

    lines += [
        f"**最大配对数：M = {analysis.max_pairs}**"
        f"（枚举 DFS 节点 {analysis.nodes}；"
        f"共 {len(analysis.schemes)} 个 M 对方案）",
        "",
    ]
    if analysis.truncated:
        lines += ["> ⚠️ 方案数达到枚举上限，以下端点不保证为全局真实端点，"
                  "请增加原位置证据收窄后重跑。", ""]

    if with_edge_table:
        lines += ["**窗内同字符候选边（零基）**", "",
                  "| 左位 i | 字符 | 可配右位 j（字符） |",
                  "| --- | --- | --- |"]
        edges = build_edges(left, right, analysis.window,
                            set(analysis.evidence.forbidden))
        for i in range(n1):
            cells = ", ".join(f"R{j}=`{right[j]}`" for j in edges[i]) or "（无）"
            lines.append(f"| L{i} | `{left[i]}` | {cells} |")
        lines.append("")

    lines += ["**全部最大配对方案的 Jaro 分数（按分数升序）**", "",
              "| # | 实配清单（左位:右位） | m | 左序 | 右序 | mism | t | Jaro 精确分 | 小数 | 达线? |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for idx, scheme in enumerate(analysis.schemes, start=1):
        if scheme.score == low and scheme.score == high:
            tag = "两端点同一分"
        elif scheme.score == low:
            tag = "最低端点"
        elif scheme.score == high:
            tag = "最高端点"
        else:
            tag = ""
        reach = "✅" if scheme.score >= analysis.threshold else "❌"
        pairs_cell = "，".join(f"{i}:{j}" for i, j in scheme.pairs)
        lines.append(
            f"| {idx}{('（'+tag+'）') if tag else ''} | {pairs_cell} "
            f"| {scheme.matched} | `{scheme.left_order}` | `{scheme.right_order}` "
            f"| {scheme.mismatches} | {scheme.transpositions} "
            f"| `{frac_text(scheme.score)}` | {float(scheme.score):.6f} | {reach} |")
    lines.append("")

    lines += [
        f"**真实可达端点：最低 `{frac_text(low)}` ≈ `{float(low):.6f}`；"
        f"最高 `{frac_text(high)}` ≈ `{float(high):.6f}`**",
        "",
        f"- 最低分实配清单（{len(low_schemes)} 个并列最低，取表中首份重放）：",
    ]
    for scheme in low_schemes:
        lines.append(f"  - {pair_list_text(left, right, scheme.pairs)}"
                     f" → `{frac_text(scheme.score)}`")
    lines.append("")
    lines += render_replay(left, right, low_schemes[0],
                           f"最低端点逐字符重放：{pair_list_text(left, right, low_schemes[0].pairs)}")

    if replay_extra and high_schemes:
        lines += [f"- 最高分实配清单（{len(high_schemes)} 个并列最高）："]
        for scheme in high_schemes:
            lines.append(f"  - {pair_list_text(left, right, scheme.pairs)}"
                         f" → `{frac_text(scheme.score)}`")
        lines.append("")
        high_replay = high_schemes[-1]
        lines += render_replay(left, right, high_replay,
                               f"最高端点逐字符重放：{pair_list_text(left, right, high_replay.pairs)}")

    if passed_low and passed_high:
        verdict = (f"**判定：最低分 {frac_text(low)} ≥ 合并线 "
                   f"{frac_text(analysis.threshold)}，全部 "
                   f"{len(analysis.schemes)} 个符合证据的最大配法都达到合并线。**")
    elif not passed_low and not passed_high:
        verdict = (f"**判定：最高分 {frac_text(high)} < 合并线 "
                   f"{frac_text(analysis.threshold)}，所有最大配法均未达线。**")
    else:
        below = sum(1 for s in analysis.schemes if s.score < analysis.threshold)
        above = len(analysis.schemes) - below
        verdict = (f"**判定：端点跨线——最低 `{frac_text(low)}` 低于合并线 "
                   f"`{frac_text(analysis.threshold)}`，最高 `{frac_text(high)}` "
                   f"达到合并线；{len(analysis.schemes)} 个最大方案中 "
                   f"{below} 个不达线、{above} 个达线。并非所有方案都会合并，"
                   f"按题设留给人工复核。**")
    lines += [verdict, ""]
    return "\n".join(lines)


def render_contradiction_showcase() -> str:
    """用一组合成矛盾证据演示“矛盾单列”的输出。"""
    showcase = analyze(
        "AABA", "ABAB",
        Evidence(required=((3, 0), (0, 0)), forbidden=((0, 0),)),
    )
    lines = [
        "## 3. 互相矛盾的原位置证据（单列）",
        "",
        "本报告两个真实场景的证据均通过校验（见各场景“原位置证据校验”），"
        "没有矛盾。工具对以下五类硬矛盾单独列示，且矛盾存在时不计算端点：",
        "",
        "- 位置越界（超出零基下标范围）；",
        "- 必配对字符不相等；",
        "- 必配对超出现行 Jaro 窗宽；",
        "- 两条必配共用同一左位置或同一右位置；",
        "- 同一位置对既被指定必配又被排除。",
        "",
        "合成演示：对 `AABA`/`ABAB` 给出必配 `3:0`（A 对 A 但位置差 3 > 窗宽 1）"
        "与 `0:0`，并禁配 `0:0`，工具输出：",
        "",
        "```text",
    ]
    for issue in showcase.issues:
        lines.append(f"[{issue.severity}] {issue.kind}: {issue.detail}")
    lines += ["```", ""]
    return "\n".join(lines)


def build_demo_report() -> str:
    free = analyze("AABA", "ABAB", Evidence())
    fixed = analyze(
        "AABA", "ABAB",
        Evidence(required=((2, 1), (3, 2))),
    )

    header = f"""# Jaro 疑似重复货签 · 原位置证据端点复核报告

- 任务编号：GSB1109-PERSONAL-43916
- 复核问题：在现行库 Jaro 窗与整数换位口径下，所有“配对数最多且符合扫描日志
  原位置证据”的方案，是否都达到本批合并线 `0.8`（= `4/5`）。
- 算法定稿：`textdistance/algorithms/edit_based.py` 的纯 Python Jaro
  （窗口见 `edit_based.py:339-342`，配对循环见 `edit_based.py:349-356`，
  整数换位计数见 `edit_based.py:363-372`，分数见 `edit_based.py:375-377`）。
- 计算工具：`review/jaro_evidence_review.py`，所有分数以 `Fraction` 精确运算；
  可用 `.venv/bin/python review/jaro_evidence_review.py demo --write review/REPORT.md` 复现。
- 验收约束：单条货签长度 ≤ 20 字符；本报告示例长度均为 4。

## 0. 结论速览

| 场景 | 证据 | 最大配对 M | 最低分 | 最高分 | 普通 Jaro 对照 | 对 0.8 合并线 |
| --- | --- | --- | --- | --- | --- | --- |
| 一、基础情形 `AABA` vs `ABAB` | 无 | 3 | `13/18` ≈ 0.722222 | `5/6` ≈ 0.833333 | `13/18` ≈ 0.722222 | 端点跨线，**留人工复核** |
| 二、固定两对原位置 | 必配 `2:1`（L2=`B`↔R1=`B`）、`3:2`（L3=`A`↔R2=`A`） | 3 | `5/6` ≈ 0.833333 | `5/6` ≈ 0.833333 | `13/18` ≈ 0.722222（库贪心不读证据） | 两端点均达标，**全部最大方案可合并** |

精确比较：`13/18 < 4/5`（65 < 72）；`5/6 > 4/5`（25 > 24）。

"""
    sections = [
        render_scenario("1. 基础情形：AABA / ABAB，无原位置证据", free),
        render_scenario("2. 加扫描日志证据：固定 (左2,右1) 与 (左3,右2)", fixed),
        render_contradiction_showcase(),
        """## 4. 复核员操作与字符级重放指引

1. 对照口径：本报告每个分数都可由脚本独立重算；普通对照直接调用仓库
   `textdistance.Jaro(external=False)`，其值与脚本复刻的库贪心配对分数一致。
2. 重放任一端点：按报告中的实配清单，先把两侧已配字符分别按原位置升序
   排成左序/右序，再按秩逐字比较；失配位数除以 2（整数向下取整）即库内
   换位计数 `t`，代入三段式 Jaro 公式即可得到精确分数。
3. 换一批货签：
   `.venv/bin/python review/jaro_evidence_review.py analyze --left <左签> --right <右签> \
--require 零基左位:零基右位 [--require ...] [--forbid 左位:右位 ...] [--threshold 0.8]`
4. 自检（含题设全部数值断言与 20 字符长度冒烟）：
   `.venv/bin/python review/jaro_evidence_review.py selftest`

## 5. 最终答复

- 基础 `AABA`/`ABAB`：窗宽按原库为 1，最多配 3 对；6 个最大配法中
  `13/18`（t=1）与 `5/6`（t=0）都真实可达，且 `13/18` 低于合并线 0.8、
  `5/6` 高于合并线——**并非所有最大配法都达标，该条必须留给人复核**，
  与题设预期一致。
- 固定证据 `2:1`（B-B）、`3:2`（A-A）后：两对证据本身合法且互斥，
  剩余位置只能再补 1 对 A-A（R0 与 L0 或 L1），仍为 M=3；两个许可配法
  的左序/右序均为 `ABA`/`ABA`，t=0，**最低=最高=`5/6`**，均 ≥ 0.8，
  即所有符合原位置证据的最大方案都会达到本批合并线。
- 普通 Jaro 对照（库贪心）在两种输入下都给出 `13/18`，因为它按左位顺序
  贪心取首个可用同字符位，恰好落在低端配法；它是有用的对照，但不能替代
  证据约束下的真实端点区间。
""",
    ]
    return header + "\n".join(sections)


# ---------------------------------------------------------------- 自检
def run_selftest() -> int:
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        status = "PASS" if condition else "FAIL"
        print(f"[{status}] {name} {detail}")
        if not condition:
            failures.append(name)

    check("window(4,4)=1", jaro_window(4, 4) == 1)
    check("window(20,20)=9", jaro_window(20, 20) == 9)
    check("window(1,1)=0", jaro_window(1, 1) == 0)
    check("window(5,3)=1", jaro_window(5, 3) == 1)

    # 复刻打分必须与仓库纯 Python Jaro 在自带测试向量上一致
    for left, right, expected in [
        ("hello", "haloa", Fraction(22, 30)),  # 0.7333...
        ("frog", "fog", Fraction(11, 12)),      # 0.9166...
        ("ATCG", "TAGC", Fraction(5, 6)),
        ("MARTHA", "MARHTA", Fraction(34, 36)),
        ("AABA", "ABAB", Fraction(13, 18)),
    ]:
        greedy = library_greedy_pairs(left, right)
        detail = score_pairs(left, right, greedy)
        lib_value = library_plain_jaro(left, right)
        check(f"scorer==library {left}/{right}",
              abs(float(detail.score) - lib_value) < 1e-12
              and abs(lib_value - float(expected)) < 1e-9,
              f"ours={detail.score} lib={lib_value:.12f} expected~{float(expected):.6f}")

    free = analyze("AABA", "ABAB", Evidence())
    check("free M=3", free.max_pairs == 3, f"M={free.max_pairs}")
    check("free scheme count=6", len(free.schemes) == 6, f"n={len(free.schemes)}")
    score_set = {s.score for s in free.schemes}
    check("free endpoint scores {13/18,5/6}",
          score_set == {Fraction(13, 18), Fraction(5, 6)},
          f"scores={sorted(map(str, score_set))}")
    low, high = free.endpoint_schemes()
    check("free 3 low / 3 high", len(low) == 3 and len(high) == 3,
          f"low={len(low)} high={len(high)}")
    check("free low representative is library greedy",
          low[0].pairs == ((0, 0), (1, 2), (2, 1)),
          f"pairs={low[0].pairs}")
    check("free verdict mixed",
          free.min_score < MERGE_LINE <= free.max_score)
    check("library control = 13/18",
          free.library_detail.score == Fraction(13, 18)
          and abs(free.library_score - 13 / 18) < 1e-12)

    fixed = analyze("AABA", "ABAB", Evidence(required=((2, 1), (3, 2))))
    check("fixed no contradictions", not fixed.contradictions,
          f"issues={[i.kind for i in fixed.issues]}")
    check("fixed M=3", fixed.max_pairs == 3, f"M={fixed.max_pairs}")
    check("fixed scheme count=2", len(fixed.schemes) == 2,
          f"n={len(fixed.schemes)}")
    check("fixed both endpoints 5/6",
          fixed.min_score == Fraction(5, 6) and fixed.max_score == Fraction(5, 6),
          f"min={fixed.min_score} max={fixed.max_score}")
    fixed_pair_sets = {s.pairs for s in fixed.schemes}
    check("fixed exact pair lists",
          fixed_pair_sets == {((0, 0), (2, 1), (3, 2)),
                              ((1, 0), (2, 1), (3, 2))},
          f"sets={sorted(fixed_pair_sets)}")
    check("fixed all reach line", fixed.min_score >= MERGE_LINE)
    check("fixed replay t=0",
          all(s.transpositions == 0 and s.left_order == s.right_order == "ABA"
              for s in fixed.schemes))

    # 矛盾证据必须被单列且不产出方案
    bad = analyze("AABA", "ABAB",
                  Evidence(required=((3, 0), (0, 0)), forbidden=((0, 0),)))
    check("contradiction detected", len(bad.contradictions) >= 3,
          f"kinds={[i.kind for i in bad.contradictions]}")
    check("contradiction yields no schemes", not bad.feasible and not bad.schemes)

    # 长度 20 验收冒烟：20 个互不相同字符的置换，枚举应迅速完成且自洽
    left20 = "ABCDEFGHIJ0123456789"
    right20 = "JIHGFEDCBA9876543210"
    big = analyze(left20, right20)
    check("length-20 smoke completes", big.max_pairs is not None and not big.truncated,
          f"M={big.max_pairs} schemes={len(big.schemes)} nodes={big.nodes}")
    check("length-20 scores self-consistent",
          all(s.score == score_pairs(left20, right20, s.pairs).score
              for s in big.schemes))

    if failures:
        print(f"\n{len(failures)} 项自检失败：{failures}")
        return 1
    print("\n全部自检通过。")
    return 0


# ---------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Jaro 原位置证据端点复核（沿用本库纯 Python Jaro 口径）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("selftest", help="运行题设数值断言与长度 20 冒烟")

    demo = sub.add_parser("demo", help="生成 AABA/ABAB 两个题设场景的完整报告")
    demo.add_argument("--write", type=Path, default=None,
                      help="把 Markdown 报告写入该路径（默认打印到 stdout）")

    analyze_cmd = sub.add_parser("analyze", help="分析任意两条货签")
    analyze_cmd.add_argument("--left", required=True)
    analyze_cmd.add_argument("--right", required=True)
    analyze_cmd.add_argument("--require", type=parse_pair, action="append",
                            default=[], metavar="L:R",
                            help="必配原位置对（零基），可重复")
    analyze_cmd.add_argument("--forbid", type=parse_pair, action="append",
                             default=[], metavar="L:R",
                             help="排除的位置对（零基），可重复")
    analyze_cmd.add_argument("--threshold", type=float, default=0.8,
                             help="合并线，默认 0.8")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "selftest":
        return run_selftest()

    if args.command == "demo":
        report = build_demo_report()
        if args.write is not None:
            args.write.parent.mkdir(parents=True, exist_ok=True)
            args.write.write_text(report, encoding="utf-8")
            print(f"报告已写入 {args.write}（{len(report)} 字符）")
        else:
            print(report)
        return 0

    if args.command == "analyze":
        threshold = Fraction(str(args.threshold)).limit_denominator(1000)
        evidence = Evidence(
            required=tuple(args.require),
            forbidden=tuple(args.forbid),
        )
        result = analyze(args.left, args.right, evidence, threshold=threshold)
        print(render_scenario("复核场景", result))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
