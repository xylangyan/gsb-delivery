"""方案规划：枚举每张票的可用落点，选出改派票数最少的可行方案。

核心不变量：
1. ``locked_exact_string`` 票只能使用票面完整串对应的 (路径, 周期)；
2. ``bare_highest_attested`` 票使用不带周期的路径，成品中该路径的最高周期
   必须是它的获批正文（本方案保留签明的实际周期 3）；
3. ``reassignable_signed`` 票可以留在原坐标（严格拒绝改派模式）或选择票内
   签明的任一批准替代路径，每选一个替代路径计 1 张改派票；
4. 同一成品 (文件, 路径, 周期) 坐标只能承载一个批准正文；坐标冲突与正文
   大小无关——即使两边正文等长，也必须报 PathCycleConflict。
"""

from __future__ import annotations

import itertools
from typing import Iterable, Sequence

from . import MERGED_LIBRARY_NAME
from .model import PathCycleConflict, Placement, PlanOption, SourceBody, Ticket, parse_object_query


def _merged_name() -> str:
    return MERGED_LIBRARY_NAME


def candidate_placements(ticket: Ticket) -> list[Placement]:
    """一张票的全部候选落点（原坐标在前，签明替代路径按优先级在后）。"""
    target_file = _merged_name()
    candidates: list[Placement] = []

    if ticket.policy == "locked_exact_string":
        path, cycle = parse_object_query(ticket.original_query)
        if cycle is None:
            raise ValueError(f"锁定串 {ticket.original_query!r} 必须带正整数周期")
        candidates.append(
            Placement(
                ticket_id=ticket.ticket_id,
                approval_id=ticket.approval_id,
                content_marker=ticket.content_marker,
                target_file=target_file,
                target_path=path,
                target_cycle=cycle,
                reassigned=False,
                choice_label="original-string",
                choice_priority=0,
            )
        )

    elif ticket.policy == "bare_highest_attested":
        path, cycle = parse_object_query(ticket.original_query)
        if cycle is not None:
            raise ValueError(f"最高版签明票的查询串不应带周期：{ticket.original_query!r}")
        attested_cycle = ticket.attested_source_cycle
        if attested_cycle is None or attested_cycle <= 0:
            raise ValueError(f"票 {ticket.ticket_id} 缺少签明的最高版周期")
        candidates.append(
            Placement(
                ticket_id=ticket.ticket_id,
                approval_id=ticket.approval_id,
                content_marker=ticket.content_marker,
                target_file=target_file,
                target_path=path,
                target_cycle=attested_cycle,
                reassigned=False,
                choice_label="attested-highest-cycle",
                choice_priority=0,
            )
        )

    elif ticket.policy == "reassignable_signed":
        path, cycle = parse_object_query(ticket.original_query)
        if cycle is None:
            raise ValueError(f"改派票原串 {ticket.original_query!r} 必须带周期")
        candidates.append(
            Placement(
                ticket_id=ticket.ticket_id,
                approval_id=ticket.approval_id,
                content_marker=ticket.content_marker,
                target_file=target_file,
                target_path=path,
                target_cycle=cycle,
                reassigned=False,
                choice_label="original-string",
                choice_priority=0,
            )
        )
        for destination in ticket.allowed_destinations:
            candidates.append(
                Placement(
                    ticket_id=ticket.ticket_id,
                    approval_id=ticket.approval_id,
                    content_marker=ticket.content_marker,
                    target_file=target_file,
                    target_path=destination.target_path,
                    target_cycle=destination.target_cycle,
                    reassigned=True,
                    choice_label=f"allowed:{destination.approval_ref}",
                    choice_priority=destination.priority,
                )
            )
    else:  # pragma: no cover - 输入表受控
        raise ValueError(f"未知票策略 {ticket.policy!r}（票 {ticket.ticket_id}）")

    return candidates


def _conflict_claimants(
    placements: Sequence[Placement],
    bodies_by_approval: dict[str, SourceBody] | None,
    tickets_by_id: dict[str, Ticket],
) -> list[dict]:
    claimants: list[dict] = []
    for placement in placements:
        ticket = tickets_by_id[placement.ticket_id]
        body = bodies_by_approval.get(placement.approval_id) if bodies_by_approval else None
        claimants.append(
            {
                "ticket_id": placement.ticket_id,
                "approval_id": placement.approval_id,
                "content_marker": placement.content_marker,
                "policy": ticket.policy,
                "choice_label": placement.choice_label,
                "source_file": ticket.source_file,
                "source_query": ticket.original_query,
                "body_sha256": body.body_sha256 if body else None,
                "payload_sha256": body.payload_sha256 if body else None,
                "body_bytes": body.body_bytes if body else None,
                "payload_bytes": body.payload_bytes if body else None,
            }
        )
    return claimants


def evaluate_plan(
    option_id: str,
    placements: Sequence[Placement],
    tickets_by_id: dict[str, Ticket],
    bodies_by_approval: dict[str, SourceBody] | None = None,
) -> PlanOption:
    reasons: list[str] = []

    coordinate_owners: dict[tuple[str, str, int], list[Placement]] = {}
    for placement in placements:
        coordinate_owners.setdefault(placement.coordinate, []).append(placement)

    for coordinate, owners in coordinate_owners.items():
        distinct_approvals = {p.approval_id for p in owners}
        if len(owners) > 1 and len(distinct_approvals) > 1:
            coord_text = f"{coordinate[1]};{coordinate[2]}"
            reasons.append(
                f"路径与周期冲突：成品坐标 {coordinate[0]}::{coord_text} 被 "
                f"{len(owners)} 张票以不同获批正文占用（"
                f"{', '.join(f'{p.ticket_id}/{p.approval_id}' for p in owners)}）"
            )

    # 不带周期的最高版约束：bare_highest_attested 落点周期必须是同路径最大周期。
    by_path: dict[tuple[str, str], list[Placement]] = {}
    for placement in placements:
        by_path.setdefault((placement.target_file, placement.target_path), []).append(placement)
    for (target_file, target_path), peers in by_path.items():
        max_cycle = max(p.target_cycle for p in peers)
        for placement in peers:
            ticket = tickets_by_id[placement.ticket_id]
            if ticket.policy == "bare_highest_attested" and placement.target_cycle != max_cycle:
                reasons.append(
                    f"票 {placement.ticket_id} 的不带周期串 {target_path} 在成品中最高周期为 "
                    f"{max_cycle}，但其签明正文落在 ;{placement.target_cycle}，裸串会读到别的版本"
                )

    reassign_count = sum(1 for p in placements if p.reassigned)
    labels = ", ".join(f"{p.ticket_id}->{p.choice_label}" for p in placements)
    return PlanOption(
        option_id=option_id,
        description=f"落点组合：{labels}",
        placements=tuple(placements),
        reassign_count=reassign_count,
        feasible=not reasons,
        infeasible_reasons=tuple(reasons),
    )


def enumerate_plans(
    tickets: Sequence[Ticket],
    *,
    refuse_reassignment: Iterable[str] | None = None,
    bodies_by_approval: dict[str, SourceBody] | None = None,
) -> list[PlanOption]:
    """枚举所有候选组合并评估可行性。

    ``refuse_reassignment`` 中的票号即使签明可改派，也只允许使用原坐标
    （用于“source2 也拒绝改派”的冲突演示）。
    """
    refuse = set(refuse_reassignment or ())
    tickets_by_id = {t.ticket_id: t for t in tickets}
    choice_lists: list[list[Placement]] = []
    for ticket in tickets:
        choices = candidate_placements(ticket)
        if ticket.ticket_id in refuse and ticket.is_reassignable:
            choices = [c for c in choices if not c.reassigned]
        choice_lists.append(choices)

    options: list[PlanOption] = []
    for index, combo in enumerate(itertools.product(*choice_lists), start=1):
        options.append(
            evaluate_plan(
                f"plan-{index:02d}",
                combo,
                tickets_by_id,
                bodies_by_approval=bodies_by_approval,
            )
        )
    return options


def select_shipment(
    tickets: Sequence[Ticket],
    *,
    refuse_reassignment: Iterable[str] | None = None,
    bodies_by_approval: dict[str, SourceBody] | None = None,
) -> tuple[PlanOption, list[PlanOption]]:
    """返回 (选中的最少改派可行方案, 全部方案)；无可行方案时抛 PathCycleConflict。"""
    options = enumerate_plans(
        tickets,
        refuse_reassignment=refuse_reassignment,
        bodies_by_approval=bodies_by_approval,
    )
    feasible = [option for option in options if option.feasible]
    if not feasible:
        # 取第一个坐标冲突生成结构化异常（严格模式下即 source2 原串碰撞）。
        for option in options:
            for reason in option.infeasible_reasons:
                if reason.startswith("路径与周期冲突"):
                    break
        conflict_option = next(
            (o for o in options if any(r.startswith("路径与周期冲突") for r in o.infeasible_reasons)),
            options[0],
        )
        collision_placements = _first_collision_placements(conflict_option)
        coordinate = collision_placements[0].coordinate if collision_placements else ("", "", 0)
        tickets_by_id = {t.ticket_id: t for t in tickets}
        claimants = _conflict_claimants(
            collision_placements, bodies_by_approval, tickets_by_id
        )
        raise PathCycleConflict(coordinate, claimants)

    # 改派票数最少；同票数列按候选优先级/枚举顺序（product 顺序已确定性）取最先。
    best_count = min(option.reassign_count for option in feasible)
    selected = next(option for option in feasible if option.reassign_count == best_count)
    marked = []
    for option in options:
        if option.option_id == selected.option_id:
            marked.append(
                PlanOption(
                    option_id=option.option_id,
                    description=option.description,
                    placements=option.placements,
                    reassign_count=option.reassign_count,
                    feasible=option.feasible,
                    selected=True,
                    infeasible_reasons=option.infeasible_reasons,
                )
            )
        else:
            marked.append(option)
    return marked[[o.option_id for o in marked].index(selected.option_id)], marked


def _first_collision_placements(option: PlanOption) -> list[Placement]:
    owners: dict[tuple[str, str, int], list[Placement]] = {}
    for placement in option.placements:
        owners.setdefault(placement.coordinate, []).append(placement)
    for coordinate, group in owners.items():
        if len(group) > 1 and len({p.approval_id for p in group}) > 1:
            return group
    return list(option.placements)
