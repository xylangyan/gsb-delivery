"""交接声明冲突判定、许可证分卷与方案比较。

术语对应题面：

* **获准口径**：每个供应卷在供应批说明里各自获准的解码口径，同一供应卷
  必须始终使用同一口径；
* **交接声明**：把多卷绑成一次共用单一口径的声明，若与各卷获准口径
  冲突，必须退回有冲突的两组原证据；
* **出库回执**：许可证允许把个别卷重新分配到两张不同出库单，但同一
  校勘组引用的多个原字段必须在两份回执上都可追。
"""

from dataclasses import dataclass, field

from legacy_reread.model import Receipt, nfc

# 交接判定时重点比对的字段身份（题名/人名子字段）
_COMPARE_KEYS = [("245", "a"), ("100", "a"), ("246", "a")]


@dataclass
class HandoffVerdict:
    """单一口径交接声明的核对结论。"""

    handoff_id: str
    forced_policy: str
    ok: bool
    accepted: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    rejected_evidence: list = field(default_factory=list)
    ascii_verifiable: list = field(default_factory=list)
    reasons: list = field(default_factory=list)


def _glyph_diffs(forced_result, approved_result):
    """对比同一卷在强制口径与获准口径下的实际字形。

    区分两种失败：strict 直接报错（``error``）与不报错但字形误读
    （``ok`` 却与获准字形不一致，MARC-8 误读 UTF-8 即属此类）。
    """
    diffs = []
    if forced_result.status == "error":
        return diffs
    for tag, code in _COMPARE_KEYS:
        for identity, forced_ref in forced_result.field_refs.items():
            if identity[1] != tag or identity[3] != code:
                continue
            approved_ref = approved_result.field_refs.get(identity)
            if approved_ref is None:
                continue
            if nfc(forced_ref.display) != nfc(approved_ref.display):
                diffs.append(
                    {
                        "identity": identity,
                        "forced_glyph": forced_ref.display,
                        "approved_glyph": approved_ref.display,
                        "forced_hex": forced_ref.byte_hex,
                        "silent_misread": forced_result.status == "ok",
                    }
                )
    return diffs


def evaluate_handoff(
    handoff_id, forced_policy, volumes, forced_results, approved_results, groups
):
    """核对“多卷共用单一口径”的交接声明。

    :param forced_policy: 交接声明强制使用的口径名；
    :param volumes: 卷定义映射（含每卷 ``approved_policy``）；
    :param forced_results: 按 ``forced_policy`` 实际回读的结果映射；
    :param approved_results: 按各卷获准口径回读的正确结果映射；
    :param groups: 已签校勘组映射。
    """
    verdict = HandoffVerdict(handoff_id=handoff_id, forced_policy=forced_policy, ok=True)

    for volume_id, volume in volumes.items():
        result = forced_results[volume_id]
        approved = volume["approved_policy"]
        if approved == forced_policy and result.status == "ok":
            verdict.accepted.append(volume_id)
            continue

        verdict.ok = False
        conflict = {
            "volume": volume_id,
            "approved_policy": approved,
            "forced_policy": forced_policy,
            "read_status": result.status,
            "exception_type": result.exception_type,
            "exception_message": result.exception_message,
            "glyph_diffs": _glyph_diffs(result, approved_results[volume_id]),
        }
        verdict.conflicts.append(conflict)
        if result.status == "error":
            detail = "strict 报错 %s" % result.exception_type
        elif conflict["glyph_diffs"]:
            bad = conflict["glyph_diffs"][0]
            detail = "未抛异常但字形误读：%r 应为 %r" % (
                bad["forced_glyph"],
                bad["approved_glyph"],
            )
        else:
            detail = "口径与获准声明不一致"
        verdict.reasons.append("卷 %s：%s" % (volume_id, detail))

    # 退回有冲突的两组原证据：只要校勘组涉及任一冲突卷，该组引用的
    # 全部原字段身份都要退，不能只退其中一卷。
    conflict_volumes = {item["volume"] for item in verdict.conflicts}
    for group in groups.values():
        group_volumes = {member.volume_id for member in group.members}
        if group_volumes & conflict_volumes:
            for identity in sorted(group.referenced_identities()):
                verdict.rejected_evidence.append(
                    {
                        "group": group.group_id,
                        "identity": identity,
                        "reason": "所属校勘组涉及冲突卷 %s"
                        % sorted(group_volumes & conflict_volumes),
                    }
                )

    # 纯 ASCII 原字段在任何口径下字节与字形都一致，明确仍可核的部分。
    # 以获准口径的正确结果为准，避免把误读字形也算进去。
    for volume_id, result in approved_results.items():
        for identity, ref in result.field_refs.items():
            if all(ord(ch) < 128 for ch in ref.display):
                verdict.ascii_verifiable.append(
                    {
                        "identity": identity,
                        "display": ref.display,
                        "byte_hex": ref.byte_hex,
                        "note": "纯 ASCII，口径切换不改变字节与字形，仍可核",
                    }
                )
    return verdict


# 两张获准的分卷方案 ---------------------------------------------------------

SPLIT_PLANS = {
    "P1": {
        "plan_id": "P1",
        "title": "方案甲：按获准口径自然分卷（MARC-8 单 / UTF-8 单）",
        "assignment": {"R1": ["JIA", "BING"], "R2": ["YI"]},
    },
    "P2": {
        "plan_id": "P2",
        "title": "方案乙：按语种校勘组聚卷（é 组单 / ASCII 组单）",
        "assignment": {"R1": ["JIA", "YI"], "R2": ["BING"]},
    },
}


def _group_traceability(assignment, groups, field_index):
    """校验同一校勘组引用的原字段在每张回执上都可追。

    许可证允许把卷重新分配到两张出库单，但要求：只要一张回执上出现了
    某个校勘组的任一卷，该组引用的全部原字段身份都要能在这张回执上
    追到（通过把组内其他卷的字段引用一并挂载实现）。
    """
    receipts = {}
    for receipt_id, volume_ids in assignment.items():
        entries = []
        seen = set()
        covered_groups = set()
        for volume_id in volume_ids:
            for group in groups.values():
                if any(member.volume_id == volume_id for member in group.members):
                    covered_groups.add(group.group_id)
        for group_id in covered_groups:
            for identity in sorted(groups[group_id].referenced_identities()):
                if identity not in seen:
                    seen.add(identity)
                    entries.append(field_index[identity])
        receipts[receipt_id] = entries
    return receipts


def evaluate_split_plan(plan, volumes, groups, field_index):
    """评估一张分卷方案，返回两张回执与计量信息。"""
    assignment = plan["assignment"]
    entries_by_receipt = _group_traceability(assignment, groups, field_index)

    receipts = []
    for receipt_id, volume_ids in assignment.items():
        receipt = Receipt(
            receipt_id=receipt_id,
            plan_id=plan["plan_id"],
            volumes=list(volume_ids),
            entries=entries_by_receipt[receipt_id],
        )
        # 校勘组可追性自检
        for group in groups.values():
            on_this_receipt = any(
                member.volume_id in volume_ids for member in group.members
            )
            if on_this_receipt:
                missing = group.referenced_identities() - receipt.traceable_identities()
                if missing:
                    receipt.notes.append("组 %s 缺少可追身份 %s" % (group.group_id, sorted(missing)))
        receipts.append(receipt)

    moved = sum(
        1
        for receipt_id, volume_ids in assignment.items()
        for volume_id in volume_ids
        if _default_receipt(volume_id) != receipt_id
    )
    return {
        "plan_id": plan["plan_id"],
        "title": plan["title"],
        "receipts": receipts,
        "signed_field_total": _count_signed_fields(groups),
        "archived_volume_moves": moved,
    }


def _default_receipt(volume_id):
    """自然归档位置：P1 的 R1= MARC-8 卷，R2= UTF-8 卷。"""
    return "R2" if volume_id == "YI" else "R1"


def _count_signed_fields(groups):
    """所有已签校勘组引用的原字段身份总数（去重）。"""
    identities = set()
    for group in groups.values():
        identities |= group.referenced_identities()
    return len(identities)


def compare_plans(volumes, groups, field_index):
    """先核最多签字段、后改最少归档卷，比较两个获准方案。"""
    evaluations = [
        evaluate_split_plan(SPLIT_PLANS[key], volumes, groups, field_index)
        for key in sorted(SPLIT_PLANS)
    ]
    # 两个方案覆盖的签字段总数相同（许可证要求全量可追），因此第一关键字
    # 持平；再按“改动最少归档卷”排序。
    ranked = sorted(
        evaluations,
        key=lambda item: (-item["signed_field_total"], item["archived_volume_moves"]),
    )
    for order, item in enumerate(ranked, start=1):
        item["rank"] = order
    return ranked


def build_receipts(plan_id, volumes, groups, field_index):
    """按指定方案编号直接构建两张出库回执。"""
    return evaluate_split_plan(SPLIT_PLANS[plan_id], volumes, groups, field_index)
