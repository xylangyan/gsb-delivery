"""
档案核对渠道：用 ``TDigest.to_dict()`` 字典和制摘要时留下的质心台账，
核对按整数采样值统计的旧报表。

每个采集分组的档案包含：

* 一个 t-digest 字典（见 :meth:`tdigest.TDigest.to_dict`）；
* 与字典 ``centroids`` 按位置对齐的质心台账，每行给出准确的观测数、
  整数值之和、实际最小值和实际最大值。

求解思路（全程精确大整数，不展开观测、不逐个枚举值域整数）：

1. 先核对台账观测数与字典质心权重、总权重一致，台账均值转双精度后与
   字典均值一致；后续一切以台账整数为准。
2. 用所有报表（及加查区间）的边界，把每个质心的值域切成若干整数板。
   同一块板里的整数对任何区间统计的归属完全相同，因此只需要板内观测数
   作为变量；板内和可取 ``x*a`` 到 ``x*b`` 之间的任意整数，总和约束于是
   归约成两个线性不等式。
3. 报表是板变量的 0/1 线性等式。先对等式做整数高斯-若尔当消元，把主元
   板变量钉成自由变量的表达式，系统归约成自由变量上的纯不等式，再用
   区间传播加分支定界求精确的相容性、最小计数和最大计数。
4. 见证只输出 ``{采样值: 次数}``，由板计数反推具体整数值，带次数的相同
   值按次数计。

历史看板仍可直接用 :meth:`tdigest.TDigest.from_dict` 读原字典看近似分位，
与本渠道互不影响。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Hashable, List, Mapping, Optional, Sequence, Tuple


class ArchiveError(ValueError):
    """档案自身对不上时抛出，定位到分组、质心位置和台账字段。"""

    def __init__(self, group: Hashable, centroid: Optional[int],
                 field_name: str, message: str):
        self.group = group
        self.centroid = centroid
        self.field = field_name
        if centroid is None:
            loc = "分组 %r" % (group,)
        else:
            loc = "分组 %r 的第 %d 号质心" % (group, centroid)
        super().__init__("%s 字段 %r %s" % (loc, field_name, message))


class ReconciliationLimitError(RuntimeError):
    """精确求解预算耗尽时抛出。

    整数区间核对在最坏情况下是 NP 难的；当极宽值域、近线性相关约束与
    超大观测数叠加时，精确求解可能需要指数级搜索。命中预算时抛出本异常
    而不是无限挂起，结果不会以近似值冒充精确值。可捕获后改用近似分位
    看板（``TDigest.from_dict``）或收窄报表/查询区间再试。
    """


# 盒传播固定点的最大轮数和一次求解的最大分支节点数。题目与现实形态
# 通常只用个位数传播轮、数百个节点即可得到精确结果；这两个上限给真实
# 复杂情形留出余量，同时让整数规划最坏情况在数秒内被明确拦下。
MAX_PROPAGATION_PASSES = 64
MAX_SEARCH_NODES = 10_000

# 单次公开调用内共享的分支节点预算，``None`` 表示不设限（仅供内部测试）。
_active_node_budget: Optional[List[int]] = None


class _node_budget:
    """在一次公开核对/加查期间启用确定性节点预算。"""

    def __enter__(self):
        global _active_node_budget
        self._previous = _active_node_budget
        _active_node_budget = [MAX_SEARCH_NODES]
        return self

    def __exit__(self, *exc):
        global _active_node_budget
        _active_node_budget = self._previous
        return False


@dataclass(frozen=True)
class CentroidLedger:
    """单个质心的准确台账。"""

    group: Hashable
    index: int
    count: int
    sum: int
    minimum: int
    maximum: int


@dataclass(frozen=True)
class Report:
    """一条旧报表：覆盖若干分组，统计闭区间 [lo, hi] 内的观测数。"""

    groups: Tuple[Hashable, ...]
    lo: int
    hi: int
    count: int


@dataclass
class ReconciliationResult:
    """一批报表的核对结果。"""

    compatible: bool
    reports: List[Report]
    standalone: List[bool]
    incompatible_reports: List[int]
    witness: Optional[Dict[Hashable, Dict[int, Dict[int, int]]]] = None


@dataclass
class RangeQueryResult:
    """区间加查结果：最小、最大计数及分别达到极值的见证。"""

    lo: int
    hi: int
    minimum: int
    maximum: int
    min_witness: Dict[Hashable, Dict[int, Dict[int, int]]]
    max_witness: Dict[Hashable, Dict[int, Dict[int, int]]]


@dataclass(frozen=True)
class _CentroidStats:
    group: Hashable
    index: int
    count: int
    sum: int
    lo: int
    hi: int


@dataclass(frozen=True)
class _Slab:
    """一块整数板：取值只能是 [a, b] 里的整数。"""

    a: int
    b: int


@dataclass
class _ReducedSystem:
    free_bounds: Dict[Any, Tuple[int, int]]
    inequalities: List[Tuple[Dict[Any, int], int]]
    pivot_expr: Dict[Any, Tuple[Dict[Any, int], int]]
    objective: Optional[Dict[Any, int]]
    constant: int


def _ceil_div(a: int, b: int) -> int:
    """b 为正数时的向上取整除法。"""
    return -((-a) // b)


def _as_int(row: Mapping[str, Any], key: str, group: Hashable,
            index: Optional[int]) -> int:
    try:
        return int(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ArchiveError(group, index, key, "无法读成整数") from exc


class Archive:
    """校验后的分组档案，只保留按 (分组, 质心位置) 存放的准确台账。"""

    def __init__(self, digests: Mapping[Hashable, Mapping[str, Any]],
                 ledgers: Mapping[Hashable, Sequence[Any]]):
        digest_groups = set(digests)
        ledger_groups = set(ledgers)
        if digest_groups != ledger_groups:
            missing = sorted(ledger_groups - digest_groups, key=repr)
            extra = sorted(digest_groups - ledger_groups, key=repr)
            raise ArchiveError(
                (missing or extra)[0], None, "group",
                "台账分组与字典分组不一致（缺字典=%r，缺台账=%r）"
                % (missing, extra))

        self.stats: Dict[Tuple[Hashable, int], _CentroidStats] = {}
        self.group_order: List[Hashable] = list(digests)
        for group in self.group_order:
            digest = digests[group]
            rows = ledgers[group]
            centroids = digest["centroids"]
            if len(rows) != len(centroids):
                raise ArchiveError(group, None, "count",
                                   "台账行数与字典质心数不一致")
            total = 0
            weight_sum = 0.0
            for index, (row, centroid) in enumerate(zip(rows, centroids)):
                stats = self._build_stats(group, index, row, centroid)
                self.stats[(group, index)] = stats
                total += stats.count
                weight_sum += float(centroid["c"])
            if float(digest["n"]) != float(total) or \
                    weight_sum != float(digest["n"]):
                raise ArchiveError(group, None, "n",
                                   "总权重与台账观测总数不一致")
        self.total_counts = {
            group: sum(st.count for (g, _), st in self.stats.items()
                       if g == group)
            for group in self.group_order
        }

    def _build_stats(self, group: Hashable, index: int, row: Any,
                     centroid: Mapping[str, Any]) -> _CentroidStats:
        if isinstance(row, CentroidLedger):
            n = int(row.count)
            s = int(row.sum)
            lo = int(row.minimum)
            hi = int(row.maximum)
        else:
            n = _as_int(row, "count", group, index)
            s = _as_int(row, "sum", group, index)
            lo = _as_int(row, "minimum", group, index)
            hi = _as_int(row, "maximum", group, index)

        if n < 0:
            raise ArchiveError(group, index, "count", "观测数为负")
        if lo > hi:
            raise ArchiveError(group, index, "minimum", "最小值大于最大值")
        if float(centroid["c"]) != float(n):
            raise ArchiveError(group, index, "count",
                               "台账观测数与字典质心权重不一致")
        if n == 0:
            if s != 0:
                raise ArchiveError(group, index, "sum",
                                   "空质心的和必须为 0")
            return _CentroidStats(group, index, 0, 0, lo, hi)
        if n and s / n != float(centroid["m"]):
            raise ArchiveError(group, index, "sum",
                               "台账均值转双精度后与字典均值不一致")
        if lo == hi:
            if s != n * lo:
                raise ArchiveError(group, index, "sum",
                                   "单点质心的和不等于最小值乘观测数")
        else:
            if n < 2:
                raise ArchiveError(group, index, "minimum",
                                   "单个观测不可能有不同的最小值和最大值")
            # 两端各至少出现一次时，总和的可达范围是闭整数区间。
            sum_min = (n - 1) * lo + hi
            sum_max = lo + (n - 1) * hi
            if not sum_min <= s <= sum_max:
                raise ArchiveError(group, index, "sum",
                                   "与观测数、最小值、最大值矛盾")
        return _CentroidStats(group, index, n, s, lo, hi)


def _coerce_report(item: Any) -> Report:
    if isinstance(item, Report):
        groups = tuple(dict.fromkeys(item.groups))
        report = Report(groups, item.lo, item.hi, item.count)
    else:
        groups = tuple(dict.fromkeys(item["groups"]))
        report = Report(groups, int(item["lo"]), int(item["hi"]),
                        int(item["count"]))
    if report.lo > report.hi:
        raise ValueError("报表值域上下界颠倒")
    if report.count < 0:
        raise ValueError("报表观测数为负")
    return report


class _IntegerProgram:
    """按整数板搭建的精确整数线性模型（等式 + 不等式）。"""

    def __init__(self, archive: Archive, reports: Sequence[Report],
                 extra_bounds: Sequence[Tuple[int, int]] = ()):
        self.archive = archive
        self.slabs: Dict[Tuple[Hashable, int], List[_Slab]] = {}
        self.var_slab: Dict[Tuple[Hashable, int, int], _Slab] = {}
        bounds: Dict[Tuple[Hashable, int, int], Tuple[int, int]] = {}
        rows: List[Tuple[str, Dict[Any, int], int]] = []

        for key, stats in archive.stats.items():
            if stats.count == 0:
                self.slabs[key] = []
                continue
            cuts = {stats.lo, stats.lo + 1, stats.hi, stats.hi + 1}
            for report in reports:
                if stats.group in report.groups:
                    cuts.add(report.lo)
                    cuts.add(report.hi + 1)
            for qlo, qhi in extra_bounds:
                cuts.add(qlo)
                cuts.add(qhi + 1)
            points = sorted(p for p in cuts if stats.lo <= p <= stats.hi + 1)
            slabs = [_Slab(points[j], points[j + 1] - 1)
                     for j in range(len(points) - 1)]
            self.slabs[key] = slabs

            count_coeffs: Dict[Any, int] = {}
            low_sum: Dict[Any, int] = {}
            high_sum: Dict[Any, int] = {}
            for j, slab in enumerate(slabs):
                var = (stats.group, stats.index, j)
                self.var_slab[var] = slab
                lower = 1 if slab.a == stats.lo or slab.b == stats.hi else 0
                bounds[var] = (lower, stats.count)
                count_coeffs[var] = 1
                low_sum[var] = slab.a
                high_sum[var] = -slab.b
            rows.append(("=", count_coeffs, stats.count))
            rows.append(("<=", low_sum, stats.sum))
            rows.append(("<=", high_sum, -stats.sum))

        for report in reports:
            coeffs: Dict[Any, int] = {}
            for group in report.groups:
                for (g, index), slabs in self.slabs.items():
                    if g != group:
                        continue
                    for j, slab in enumerate(slabs):
                        if report.lo <= slab.a and slab.b <= report.hi:
                            coeffs[(g, index, j)] = 1
            rows.append(("=", coeffs, report.count))

        self.bounds = bounds
        self.rows = rows

    def objective(self, lo: int, hi: int,
                  groups: Sequence[Hashable]) -> Tuple[Dict[Any, int], int]:
        coeffs: Dict[Any, int] = {}
        for group in groups:
            for (g, index), slabs in self.slabs.items():
                if g != group:
                    continue
                for j, slab in enumerate(slabs):
                    if lo <= slab.a and slab.b <= hi:
                        coeffs[(g, index, j)] = 1
        return coeffs, 0

    def witness(self, assignment: Mapping[Any, int]
                ) -> Dict[Hashable, Dict[int, Dict[int, int]]]:
        out: Dict[Hashable, Dict[int, Dict[int, int]]] = {}
        for key, stats in self.archive.stats.items():
            group, index = key
            slabs = self.slabs.get(key, [])
            chosen = [(self.var_slab[(group, index, j)],
                       assignment.get((group, index, j), 0))
                      for j in range(len(slabs))]
            remainder = stats.sum - sum(slab.a * x for slab, x in chosen)
            counts: Dict[int, int] = {}
            for slab, x in chosen:
                if x == 0:
                    continue
                units = min(remainder, x * (slab.b - slab.a))
                remainder -= units
                q, r = divmod(units, x)
                if x - r:
                    counts[slab.a + q] = x - r
                if r:
                    counts[slab.a + q + 1] = r
            out.setdefault(group, {})[index] = counts
        return out


def _propagate(bounds: Dict[Any, Tuple[int, int]],
               rows: Sequence[Tuple[str, Dict[Any, int], int]]) -> bool:
    """区间传播收紧变量盒，返回 False 表示可证伪。

    传播只收紧（健全近似），达到轮次上限后提前停止不会误判，只会把剩余
    工作交给分支；近线性相关约束下逐单位收敛的最坏情况因此被预算兜底。
    """
    changed = True
    passes = 0
    while changed:
        passes += 1
        if passes > MAX_PROPAGATION_PASSES:
            break
        changed = False
        for sense, coeffs, rhs in rows:
            for var, aj in coeffs.items():
                if aj == 0:
                    continue
                lb, ub = bounds[var]
                others_min = 0
                others_max = 0
                for other, ak in coeffs.items():
                    if other == var:
                        continue
                    olb, oub = bounds[other]
                    others_min += min(ak * olb, ak * oub)
                    others_max += max(ak * olb, ak * oub)
                # 存在一组他人取值时，aj*x 必须落入区间 [lo, hi]；
                # 不等式只有上界，下界为负无穷。
                if sense == "=":
                    lo = rhs - others_max
                    hi = rhs - others_min
                    if aj > 0:
                        new_lb = _ceil_div(lo, aj)
                        new_ub = hi // aj
                    else:
                        q = -aj
                        new_lb = _ceil_div(-hi, q)
                        new_ub = (-lo) // q
                elif aj > 0:
                    new_lb = lb
                    new_ub = (rhs - others_min) // aj
                else:
                    q = -aj
                    new_lb = _ceil_div(others_min - rhs, q)
                    new_ub = ub
                if new_lb > new_ub:
                    return False
                if new_lb > lb or new_ub < ub:
                    bounds[var] = (max(lb, new_lb), min(ub, new_ub))
                    changed = True

    for sense, coeffs, rhs in rows:
        lhs_min = lhs_max = 0
        for var, coef in coeffs.items():
            lb, ub = bounds[var]
            lhs_min += min(coef * lb, coef * ub)
            lhs_max += max(coef * lb, coef * ub)
        if lhs_min > rhs or (sense == "=" and lhs_max < rhs):
            return False
    return True


def _gauss_eliminate(equalities: Sequence[Tuple[Dict[Any, int], int]]
                     ) -> Optional[List[Tuple[Any, Dict[Any, int], int]]]:
    """对整数等式做高斯-若尔当消元，矛盾时返回 ``None``。

    返回主元行 ``(主元变量, 系数表, 常数)``，含义为
    ``主元 = 常数 - Σ系数[v]·v``。
    """
    table = [dict(coeffs) for coeffs, _ in equalities]
    rhs = [const for _, const in equalities]
    used = [False] * len(table)

    order: List[Any] = []
    seen = set()
    for coeffs in table:
        for var in coeffs:
            if var not in seen:
                seen.add(var)
                order.append(var)

    pivot_rows: List[Tuple[Any, int]] = []
    for pivot in order:
        row_idx = next((i for i, coeffs in enumerate(table)
                        if not used[i] and coeffs.get(pivot)), None)
        if row_idx is None:
            continue
        used[row_idx] = True
        if table[row_idx][pivot] != 1:
            table[row_idx] = {v: -c for v, c in table[row_idx].items()}
            rhs[row_idx] = -rhs[row_idx]
        pivot_row = table[row_idx]
        pivot_rhs = rhs[row_idx]
        pivot_rows.append((pivot, row_idx))
        for i, other in enumerate(table):
            factor = other.get(pivot)
            if i == row_idx or not factor:
                continue
            reduced = dict(other)
            reduced.pop(pivot, None)
            for var, coef in pivot_row.items():
                if var == pivot:
                    continue
                value = reduced.get(var, 0) - factor * coef
                if value:
                    reduced[var] = value
                else:
                    reduced.pop(var, None)
            table[i] = reduced
            rhs[i] -= factor * pivot_rhs

    for i, coeffs in enumerate(table):
        if not used[i] and not any(coeffs.values()) and rhs[i] != 0:
            return None
    return [(pivot, table[i], rhs[i]) for pivot, i in pivot_rows]


def _reduce_system(bounds: Dict[Any, Tuple[int, int]],
                   rows: Sequence[Tuple[str, Dict[Any, int], int]],
                   objective: Optional[Dict[Any, int]]
                   ) -> Optional[_ReducedSystem]:
    """高斯消元钉死等式主元，把系统归约成自由变量上的纯不等式。"""
    equalities = [(coeffs, const) for sense, coeffs, const in rows
                  if sense == "="]
    inequalities = [(coeffs, const) for sense, coeffs, const in rows
                    if sense == "<="]
    for coeffs, const in equalities:
        if not any(coeffs.values()) and const != 0:
            return None
    for coeffs, const in inequalities:
        if not any(coeffs.values()) and const < 0:
            return None

    pivots = _gauss_eliminate(equalities)
    if pivots is None:
        return None
    pivot_set = {pivot for pivot, _, _ in pivots}
    pivot_expr: Dict[Any, Tuple[Dict[Any, int], int]] = {}
    for pivot, coeffs, const in pivots:
        expr = {var: -coef for var, coef in coeffs.items() if var != pivot}
        pivot_expr[pivot] = (expr, const)

    def substitute(terms: Mapping[Any, int]
                   ) -> Tuple[Dict[Any, int], int]:
        out: Dict[Any, int] = {}
        const_shift = 0
        for var, coef in terms.items():
            if var not in pivot_set:
                out[var] = out.get(var, 0) + coef
                continue
            expr, const = pivot_expr[var]
            const_shift += coef * const
            for free_var, expr_coef in expr.items():
                out[free_var] = out.get(free_var, 0) + coef * expr_coef
        return {v: c for v, c in out.items() if c}, const_shift

    reduced_rows: List[Tuple[Dict[Any, int], int]] = []
    for coeffs, const in inequalities:
        free_coeffs, shift = substitute(coeffs)
        rhs = const - shift
        if not free_coeffs and rhs < 0:
            return None
        if free_coeffs:
            reduced_rows.append((free_coeffs, rhs))

    for pivot, (expr, const) in pivot_expr.items():
        lower, upper = bounds[pivot]
        up = ({v: c for v, c in expr.items() if c}, upper - const)
        down = ({v: -c for v, c in expr.items() if -c}, const - lower)
        for free_coeffs, rhs in (up, down):
            if not free_coeffs and rhs < 0:
                return None
            if free_coeffs:
                reduced_rows.append((free_coeffs, rhs))

    free_bounds = {var: box for var, box in bounds.items()
                   if var not in pivot_set}
    free_objective = None
    constant = 0
    if objective is not None:
        free_objective, constant = substitute(objective)
    return _ReducedSystem(free_bounds, reduced_rows, pivot_expr,
                          free_objective, constant)


def _free_components(free_bounds: Dict[Any, Tuple[int, int]],
                     inequalities: Sequence[Tuple[Dict[Any, int], int]]
                     ) -> List[set]:
    parent = {var: var for var in free_bounds}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for coeffs, _ in inequalities:
        members = [var for var in coeffs if var in parent]
        for var in members[1:]:
            root_a, root_b = find(members[0]), find(var)
            if root_a != root_b:
                parent[root_b] = root_a
    grouped: Dict[Any, set] = {}
    for var in free_bounds:
        grouped.setdefault(find(var), set()).add(var)
    return list(grouped.values())


def _feasible_box(box: Dict[Any, Tuple[int, int]],
                  inequalities: Sequence[Tuple[Dict[Any, int], int]],
                  extra: Sequence[Tuple[Dict[Any, int], int]] = ()
                  ) -> Optional[Dict[Any, int]]:
    """纯可行性盒求解：区间传播 + 最小域分支，找到第一个可行解即返回。"""
    rows = [("<=", coeffs, rhs) for coeffs, rhs in inequalities]
    rows += [("<=", coeffs, rhs) for coeffs, rhs in extra]
    stack = [dict(box)]
    while stack:
        if _active_node_budget is not None:
            _active_node_budget[0] -= 1
            if _active_node_budget[0] < 0:
                raise ReconciliationLimitError(
                    "精确求解分支节点超过预算 %d；这是整数规划最坏情况，"
                    "请收窄报表/查询区间或改用近似分位看板"
                    % MAX_SEARCH_NODES)
        boxes = stack.pop()
        if not _propagate(boxes, rows):
            continue

        branched = None
        for var, (lower, upper) in boxes.items():
            if lower == upper:
                continue
            if branched is None or upper - lower < \
                    boxes[branched][1] - boxes[branched][0]:
                branched = var
        if branched is None:
            return {var: lower for var, (lower, _) in boxes.items()}

        lower, upper = boxes[branched]
        mid = (lower + upper) // 2
        for next_lb, next_ub in ((mid + 1, upper), (lower, mid)):
            if next_lb > next_ub:
                continue
            child = dict(boxes)
            child[branched] = (next_lb, next_ub)
            stack.append(child)
    return None


def _solve_component(box: Dict[Any, Tuple[int, int]],
                     inequalities: Sequence[Tuple[Dict[Any, int], int]],
                     objective: Optional[Dict[Any, int]],
                     maximize: bool
                     ) -> Optional[Tuple[int, Dict[Any, int]]]:
    """自由变量连通分量求解；目标极值用目标值二分 + 可行性判定。"""
    if objective is None:
        assignment = _feasible_box(box, inequalities)
        return None if assignment is None else (0, assignment)

    if _feasible_box(box, inequalities) is None:
        return None

    obj_lo = obj_hi = 0
    for var, coef in objective.items():
        lower, upper = box[var]
        obj_lo += min(coef * lower, coef * upper)
        obj_hi += max(coef * lower, coef * upper)

    best: Optional[Tuple[int, Dict[Any, int]]] = None
    low, high = obj_lo, obj_hi
    while low <= high:
        mid = (low + high) // 2
        if maximize:
            cut = ({var: -coef for var, coef in objective.items()}, -mid)
        else:
            cut = (dict(objective), mid)
        assignment = _feasible_box(box, inequalities, [cut])
        if assignment is None:
            if maximize:
                high = mid - 1
            else:
                low = mid + 1
            continue
        best = (mid, assignment)
        if maximize:
            low = mid + 1
        else:
            high = mid - 1
    return best


def _search(bounds: Dict[Any, Tuple[int, int]],
            rows: Sequence[Tuple[str, Dict[Any, int], int]],
            objective: Optional[Dict[Any, int]] = None,
            maximize: bool = False,
            cutoff: Optional[int] = None
            ) -> Optional[Tuple[int, Dict[Any, int]]]:
    """等式高斯消元 + 自由变量不等式传播与分支定界。"""
    reduced = _reduce_system(bounds, rows, objective)
    if reduced is None:
        return None

    assignment: Dict[Any, int] = {}
    total = reduced.constant
    for members in _free_components(reduced.free_bounds,
                                    reduced.inequalities):
        box = {var: reduced.free_bounds[var] for var in members}
        sub_ineq = [(coeffs, rhs) for coeffs, rhs in reduced.inequalities
                    if any(var in coeffs for var in members)]
        sub_obj = None
        if reduced.objective is not None:
            sub_obj = {var: coef for var, coef in
                       reduced.objective.items() if var in members}
        found = _solve_component(box, sub_ineq, sub_obj, maximize)
        if found is None:
            return None
        value, partial = found
        total += value
        assignment.update(partial)

    for var, (lower, upper) in reduced.free_bounds.items():
        if var in assignment:
            continue
        if reduced.objective and var in reduced.objective:
            coef = reduced.objective[var]
            chosen = upper if (coef > 0) == maximize else lower
            total += coef * chosen
        else:
            chosen = lower
        assignment[var] = chosen

    for pivot, (expr, const) in reduced.pivot_expr.items():
        assignment[pivot] = const + sum(coef * assignment[var]
                                        for var, coef in expr.items())
    if cutoff is not None and (
            (maximize and total <= cutoff) or
            (not maximize and total >= cutoff)):
        return None
    return total, assignment


def _feasible(program: _IntegerProgram,
              rows: Optional[Sequence[Tuple[str, Dict[Any, int], int]]] = None
              ) -> Optional[Dict[Any, int]]:
    rows = program.rows if rows is None else rows
    found = _search(program.bounds, rows)
    return None if found is None else found[1]


def reconcile(digests: Mapping[Hashable, Mapping[str, Any]],
              ledgers: Mapping[Hashable, Sequence[Any]],
              reports: Sequence[Any]) -> ReconciliationResult:
    """核对一批报表是否可能来自同一批观测。

    相容时返回能同时满足所有报表的见证（按分组、质心列出采样值和次数）；
    不相容时 ``compatible`` 为假，并单列自身就不可能成立的报表编号。
    档案自身对不上时抛 :class:`ArchiveError`；精确求解预算耗尽时抛
    :class:`ReconciliationLimitError`。
    """
    with _node_budget():
        archive = Archive(digests, ledgers)
        coerced = [_coerce_report(item) for item in reports]
        for report in coerced:
            unknown = [g for g in report.groups
                       if g not in archive.total_counts]
            if unknown:
                raise ArchiveError(unknown[0], None, "group",
                                   "报表引用了档案里不存在的分组")

        standalone: List[bool] = []
        incompatible: List[int] = []
        for index, report in enumerate(coerced):
            single = _IntegerProgram(archive, [report])
            ok = _feasible(single) is not None
            standalone.append(ok)
            if not ok:
                incompatible.append(index)

        program = _IntegerProgram(archive, coerced)
        found = _feasible(program)
        if found is None:
            return ReconciliationResult(
                False, coerced, standalone, incompatible)
        return ReconciliationResult(
            True, coerced, standalone, incompatible,
            program.witness(found))


def range_extrema(digests: Mapping[Hashable, Mapping[str, Any]],
                  ledgers: Mapping[Hashable, Sequence[Any]],
                  reports: Sequence[Any], lo: int, hi: int,
                  groups: Optional[Sequence[Hashable]] = None
                  ) -> RangeQueryResult:
    """在相容来件之上加查闭区间 [lo, hi] 的计数最小值和最大值。

    约束只来自 ``reports``；未被某条报表覆盖的分组观测不计入那条报表，
    但所有分组始终共用同一批观测。返回分别达到最小、最大计数的两个见证。
    精确求解预算耗尽时抛 :class:`ReconciliationLimitError`。
    """
    lo, hi = int(lo), int(hi)
    if lo > hi:
        raise ValueError("查询区间上下界颠倒")
    with _node_budget():
        archive = Archive(digests, ledgers)
        coerced = [_coerce_report(item) for item in reports]
        program = _IntegerProgram(archive, coerced, extra_bounds=[(lo, hi)])
        if _feasible(program) is None:
            raise ValueError("来件不相容，无法加查区间")

        scope = tuple(archive.group_order) if groups is None \
            else tuple(groups)
        unknown = [g for g in scope if g not in archive.total_counts]
        if unknown:
            raise ArchiveError(unknown[0], None, "group",
                               "查询引用了档案里不存在的分组")

        objective, _ = program.objective(lo, hi, scope)
        min_found = _search(program.bounds, program.rows, objective, False)
        max_found = _search(program.bounds, program.rows, objective, True)
        assert min_found is not None and max_found is not None
        return RangeQueryResult(
            lo, hi, min_found[0], max_found[0],
            program.witness(min_found[1]),
            program.witness(max_found[1]))
