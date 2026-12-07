"""Compatibility rules for a candidate output volume.

Rules enforced on the actual original fields that would be packed together:

1. single family only: same parameter, same regular grid definition, same
   level and normal forecast ``time``/``step`` fields;
2. observation station: every ``(time, step)`` coordinate combination maps to
   exactly one original message (duplicate headers must go to different
   volumes, otherwise cfgrib's OnDiskArray silently keeps the first);
3. no Cartesian holes: the present ``(time, step)`` pairs must equal the full
   product of the volume's distinct ``time`` and ``step`` axes -- otherwise
   cfgrib materialises phantom cells as NaN that downstream would read as
   genuinely reported missing;
4. handover station: cfgrib's ``valid_time = time + step`` must be injective
   inside the volume (a valid time may recur across different volumes).

Real fields whose values are all missing are ordinary messages and never
affect these structural checks.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Sequence

from .model import MessageInfo, VolumeCheck, Violation
from .timeutils import format_step, iso_utc


def family_signature(info: MessageInfo) -> tuple[object, ...]:
    """Identity of the processing family (parameter / grid / level / time kind)."""
    return (
        info.edition,
        info.param_id,
        info.short_name,
        info.grid_type,
        info.grid_md5,
        info.type_of_level,
        round(info.level, 6),
        info.step_type,
    )


def _ref_descriptor(info: MessageInfo, group_id: str | None = None) -> dict:
    return {
        "source": info.source_label,
        "source_file": info.source_name,
        "original_message_number": info.number,
        "sha256": info.sha256,
        "group_id": group_id,
        "time": iso_utc(info.time_s),
        "step": format_step(info.step_s),
        "valid_time": iso_utc(info.valid_s),
        "all_missing": info.all_missing,
    }


def check_volume(
    messages: Sequence[MessageInfo],
    *,
    group_of: dict[str, str] | None = None,
    check_family: bool = True,
) -> VolumeCheck:
    """Evaluate all volume rules for the given ordered message list."""
    group_of = group_of or {}
    violations: list[Violation] = []

    if check_family and messages:
        signatures = {family_signature(info) for info in messages}
        if len(signatures) > 1:
            described = sorted(
                {
                    f"param={info.param_id}/{info.short_name} grid={info.grid_summary} "
                    f"level={info.type_of_level}={info.level:g} stepType={info.step_type}"
                    for info in messages
                }
            )
            violations.append(
                Violation(
                    kind="family_mismatch",
                    message=(
                        "同一册只允许同一参数、同一规则网格、同一层和正常预报时间字段，"
                        f"发现 {len(signatures)} 个不同族：" + " | ".join(described)
                    ),
                    refs=[_ref_descriptor(m, group_of.get(_message_group_key(m))) for m in messages],
                    detail={"families": described},
                )
            )

    times_sorted = sorted({m.time_s for m in messages})
    steps_sorted = sorted({m.step_s for m in messages})

    pair_messages: dict[tuple[int, int], list[MessageInfo]] = defaultdict(list)
    valid_messages: dict[int, list[MessageInfo]] = defaultdict(list)
    for message in messages:
        pair_messages[message.coord_key].append(message)
        valid_messages[message.valid_s].append(message)

    duplicate_refs: list[dict] = []
    duplicate_details: list[dict] = []
    for (time_s, step_s), members in sorted(pair_messages.items()):
        if len(members) > 1:
            refs = [_ref_descriptor(m, group_of.get(_message_group_key(m))) for m in members]
            duplicate_refs.extend(refs)
            duplicate_details.append(
                {
                    "time": iso_utc(time_s),
                    "step": format_step(step_s),
                    "coordinate": [time_s, step_s],
                    "original_messages": [
                        {
                            "source": m.source_label,
                            "original_message_number": m.number,
                            "group_id": group_of.get(_message_group_key(m)),
                        }
                        for m in members
                    ],
                }
            )
    if duplicate_details:
        violations.append(
            Violation(
                kind="duplicate_coordinate",
                message=(
                    "同一册内存在相同 (time, step) 坐标的两份原场，cfgrib 只会保留其中一份；"
                    "两份原件必须分属不同册："
                    + "; ".join(
                        f"{d['time']} + {d['step']} -> "
                        + ", ".join(
                            f"{r['source']}#msg{r['original_message_number']}"
                            + (f"(组 {r['group_id']})" if r.get("group_id") else "")
                            for r in d["original_messages"]
                        )
                        for d in duplicate_details
                    )
                ),
                refs=duplicate_refs,
                detail={"coordinates": duplicate_details},
            )
        )

    present_pairs = set(pair_messages)
    phantom_cells = [
        (time_s, step_s)
        for time_s in times_sorted
        for step_s in steps_sorted
        if (time_s, step_s) not in present_pairs
    ]
    if phantom_cells:
        violations.append(
            Violation(
                kind="phantom_cell",
                message=(
                    "起点、步长各自成轴后出现没有原场的笛卡尔空位，cfgrib 会把它读成全缺测，"
                    "不允许留这种空位："
                    + ", ".join(f"({iso_utc(t)}, {format_step(s)})" for t, s in phantom_cells)
                ),
                refs=[
                    _ref_descriptor(m, group_of.get(_message_group_key(m)))
                    for m in messages
                    if m.coord_key in present_pairs
                ],
                detail={
                    "time_axis": [iso_utc(t) for t in times_sorted],
                    "step_axis": [format_step(s) for s in steps_sorted],
                    "phantom_cells": [
                        {"time": iso_utc(t), "step": format_step(s), "coordinate": [t, s]}
                        for t, s in phantom_cells
                    ],
                },
            )
        )

    collision_details: list[dict] = []
    collision_refs: list[dict] = []
    for valid_s, members in sorted(valid_messages.items()):
        if len(members) > 1:
            refs = [_ref_descriptor(m, group_of.get(_message_group_key(m))) for m in members]
            collision_refs.extend(refs)
            collision_details.append(
                {
                    "valid_time": iso_utc(valid_s),
                    "valid_seconds": valid_s,
                    "fields": [
                        {
                            "time": iso_utc(m.time_s),
                            "step": format_step(m.step_s),
                            "source": m.source_label,
                            "original_message_number": m.number,
                            "group_id": group_of.get(_message_group_key(m)),
                        }
                        for m in members
                    ],
                }
            )
    if collision_details:
        violations.append(
            Violation(
                kind="valid_time_collision",
                message=(
                    "同一册内 cfgrib valid_time 有效时刻撞车，交接台要求每个有效时刻本册只对应一份场："
                    + "; ".join(
                        f"{d['valid_time']} <- "
                        + ", ".join(
                            f"({f['time']}, {f['step']}) "
                            f"{f['source']}#msg{f['original_message_number']}"
                            + (f"(组 {f['group_id']})" if f.get("group_id") else "")
                            for f in d["fields"]
                        )
                        for d in collision_details
                    )
                ),
                refs=collision_refs,
                detail={"collisions": collision_details},
            )
        )

    return VolumeCheck(
        messages=list(messages),
        times_sorted=times_sorted,
        steps_sorted=steps_sorted,
        pair_messages=dict(pair_messages),
        valid_messages=dict(valid_messages),
        phantom_cells=phantom_cells,
        violations=violations,
    )


def _message_group_key(message: MessageInfo) -> str:
    # MessageInfo does not carry group id; callers pass group_of keyed by
    # ``(source_label, number)``. This helper is replaced at call sites via
    # ``group_of`` keys built the same way.
    return f"{message.source_label}#{message.number}"


def build_group_of(group_messages: Iterable[tuple[str, Sequence[MessageInfo]]]) -> dict[str, str]:
    """Build the ``(source_label, number) -> group_id`` lookup used in reports."""
    group_of: dict[str, str] = {}
    for group_id, messages in group_messages:
        for message in messages:
            group_of[f"{message.source_label}#{message.number}"] = group_id
    return group_of


def check_group_internal(group_id: str, messages: Sequence[MessageInfo]) -> list[Violation]:
    """Return violations that can never be repaired by merging groups.

    Duplicate coordinates and valid-time collisions are monotonic: adding more
    messages cannot remove them, and an indivisible group carries all its
    messages into every volume it joins.
    """
    check = check_volume(
        messages,
        group_of={f"{m.source_label}#{m.number}": group_id for m in messages},
    )
    return [
        violation
        for violation in check.violations
        if violation.kind in {"duplicate_coordinate", "valid_time_collision", "family_mismatch"}
    ]
