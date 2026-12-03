"""旧设备经过批准的出卷选项：查表选型后再走旧读口复核。

两条有调整权的示数（调整项）各自只能从查表许可的几个写入值里取，每个写入值
带代价；其中一张票规定同一批内两处用同一编号，也就是同一个物理原项在多个
位置出现，这些位置必须共用同一次选择，不能在第二处悄悄换成另一种写法。

选型不是按单条合法性拍板，而是把每种候选写成真带、用旧读口的
``RepeatUntil`` 实际重开：累计按编码后的真实读回量（乘十后）计算，同时把
实际读到的编号和首个停点交人核。只有首个停点恰好是最后一条、且读回总示数
落在归档单区间内的候选才可行，可行候选里取代价最小的。
"""

from itertools import product

from construct import RepeatError, StreamError

from .roll import (
    SEAL_BYTE,
    ApprovalError,
    entries_reader,
    entry_struct,
    normalize_entries,
    release_roll,
    scan_roll,
)
from collections import namedtuple

Option = namedtuple("Option", ["reading", "cost"])
Adjustable = namedtuple("Adjustable", ["item_id", "number", "positions", "options"])
Position = namedtuple("Position", ["item_id", "number", "reading"])
CandidateReport = namedtuple(
    "CandidateReport",
    [
        "choices",
        "cost",
        "entries",
        "readback_numbers",
        "stop_line",
        "stop_reason",
        "cumulative_reading",
        "total_reading",
        "feasible",
        "rejection",
    ],
)
ApprovedRoll = namedtuple("ApprovedRoll", ["best", "release", "reports"])


class RollPlan:
    """一批待出卷的位置清单和调整项查表许可。

    :param positions: 有序位置列表，每项是 :class:`Position`；调整位置的
        ``reading`` 为 None，并通过 ``item_id`` 指向调整项。
    :param adjustables: :class:`Adjustable` 列表，同一个物理原项的多个位置
        共用一个调整项，保证两处编号和写入选择一致。
    """

    def __init__(self, positions, adjustables):
        self.positions = list(positions)
        self.adjustables = {item.item_id: item for item in adjustables}
        self._validate()

    def _validate(self):
        if not self.positions:
            raise ValueError("批次至少要有一个位置")
        seen_positions = set()
        for item in self.adjustables.values():
            if not item.positions:
                raise ValueError(f"调整项 {item.item_id} 至少要占一个位置")
            for pos in item.positions:
                if not 1 <= pos <= len(self.positions):
                    raise ValueError(f"调整项 {item.item_id} 的位置 {pos} 超出清单")
                if pos in seen_positions:
                    raise ValueError(f"位置 {pos} 被多个调整项占用")
                seen_positions.add(pos)
                actual = self.positions[pos - 1]
                if actual.item_id != item.item_id:
                    raise ValueError(
                        f"位置 {pos} 的物理原项与调整项 {item.item_id} 不一致"
                    )
                if actual.number != item.number:
                    raise ValueError(
                        f"票 {item.item_id} 要求同编号 {item.number}，"
                        f"位置 {pos} 却登记为 {actual.number}"
                    )
                if actual.reading is not None:
                    raise ValueError(f"调整位置 {pos} 不应预置示数")
            if len({opt.reading for opt in item.options}) != len(item.options):
                raise ValueError(f"调整项 {item.item_id} 的查表写入值重复")

    def entries_for(self, choices):
        """按一次选型把全部位置展开成定宽条目，联动位置强制同一种选择。"""
        if set(choices) != set(self.adjustables):
            raise ValueError("选型必须覆盖且只能覆盖全部调整项")
        entries = []
        for index, position in enumerate(self.positions, start=1):
            if position.item_id is None:
                entries.append(dict(number=position.number, reading=position.reading))
                continue
            item = self.adjustables[position.item_id]
            allowed = {opt.reading for opt in item.options}
            if choices[position.item_id] not in allowed:
                raise ValueError(
                    f"位置 {index} 的写入值 {choices[position.item_id]} "
                    f"不在调整项 {position.item_id} 的查表许可内"
                )
            entries.append(
                dict(number=item.number, reading=choices[position.item_id])
            )
        return entries


def _cost_of(item_id, choices, plan):
    item = plan.adjustables[item_id]
    chosen_reading = choices[item_id]
    return next(opt.cost for opt in item.options if opt.reading == chosen_reading)


def evaluate_candidate(plan, choices, archive_range):
    """把候选写成真带，用旧读口 RepeatUntil 实际重开并给出人核信息。"""
    entries = plan.entries_for(choices)
    normalized = normalize_entries(entries)
    body = b"".join(entry_struct.build(entry) for entry in normalized)
    cost = sum(_cost_of(item_id, choices, plan) for item_id in plan.adjustables)

    try:
        parsed = entries_reader.parse(body)
        readback_numbers = [entry.number for entry in parsed]
        stop_line = len(parsed)
    except (RepeatError, StreamError):
        readback_numbers = [entry["number"] for entry in entries]
        stop_line = None

    diagnostic = scan_roll(body + bytes([SEAL_BYTE]))
    total_reading = diagnostic.entries[-1].cumulative_reading
    if diagnostic.stop is None:
        stop_reason = None
        cumulative_at_stop = total_reading
    else:
        stop_reason = diagnostic.stop.reason
        cumulative_at_stop = diagnostic.stop.cumulative_reading

    low, high = archive_range
    rejection = None
    if stop_line is None:
        rejection = "no_stop"
    elif stop_line != len(plan.positions):
        rejection = f"early_stop_at_line_{stop_line}"
    elif not low <= total_reading <= high:
        rejection = "total_reading_out_of_archive_range"

    return CandidateReport(
        choices=dict(choices),
        cost=cost,
        entries=entries,
        readback_numbers=readback_numbers,
        stop_line=stop_line,
        stop_reason=stop_reason,
        cumulative_reading=cumulative_at_stop,
        total_reading=total_reading,
        feasible=rejection is None,
        rejection=rejection,
    )


def _all_choice_combos(plan):
    item_ids = list(plan.adjustables)
    option_lists = [
        [opt.reading for opt in plan.adjustables[item_id].options]
        for item_id in item_ids
    ]
    for combo in product(*option_lists):
        yield dict(zip(item_ids, combo))


def search_approved_roll(plan, archive_range):
    """枚举全部查表组合，返回可行候选报告（代价最小在前）和全部报告。"""
    reports = [
        evaluate_candidate(plan, choices, archive_range)
        for choices in _all_choice_combos(plan)
    ]
    feasible = [report for report in reports if report.feasible]
    if not feasible:
        raise ApprovalError(
            "没有任何批准候选能让旧读口在卷尾唯一停点且总示数落在归档区间",
            cheapest=min(reports, key=lambda report: report.cost),
        )
    feasible.sort(key=lambda report: (report.cost, tuple(report.choices.items())))
    return feasible[0], reports


def approve_roll(plan, archive_range):
    """选定最小代价可行候选，并通过 :func:`release_roll` 的旧读口闸门出卷。"""
    best, reports = search_approved_roll(plan, archive_range)
    release = release_roll(best.entries)
    return ApprovedRoll(best=best, release=release, reports=reports)


def demo_plan():
    """题面小样：调整项 X 占第一、二处（同票同编号 2），Y 占第三处，末条固定。"""
    positions = [
        Position(item_id="X", number=2, reading=None),
        Position(item_id="X", number=2, reading=None),
        Position(item_id="Y", number=4, reading=None),
        Position(item_id=None, number=5, reading=10),
    ]
    adjustables = [
        Adjustable(
            item_id="X",
            number=2,
            positions=(1, 2),
            options=[Option(reading=10, cost=1), Option(reading=20, cost=2)],
        ),
        Adjustable(
            item_id="Y",
            number=4,
            positions=(3,),
            options=[Option(reading=20, cost=1), Option(reading=10, cost=2)],
        ),
    ]
    return RollPlan(positions, adjustables)


ARCHIVE_RANGE_DEMO = (35, 45)
