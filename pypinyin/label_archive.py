# -*- coding: utf-8 -*-
"""货签归档：两路识别结果的同位相容核查。

货签有两路识别记录：

* 声母路：每个实收读数是库的严格声母（``Style.INITIALS``, ``strict=True``），
  零声母字的合法输出是空字符串 ``""``；
* 韵调路：每个实收读数是数字调韵母（``Style.FINALS_TONE3``, ``strict=True``），
  例如 ``ang2``、``ing2``。

两台机器各自跳过登记过的坏读数，保留下来的读数沿原次序排列；没有实收读数的
原字符位置只能落在该路 ``allowed_missing``（已批准漏读位置）之内。分隔符
（标点、空白等非汉字字符）根本不是读音位置，与汉字的合法空声母是两回事。

核查的关键约束：同一个原字符位置上，两路若都有实收读数，两个值必须来自
**同一个候选读音**——先用定版 pypinyin 词表的单风格调用拿到该字的全部候选
数字调音节（``pinyin(..., Style.TONE3, heteronym=True)``），再对每个候选
读音分别走库自己的声母/数字调韵母风格转换，得到成对的
``(initial, final_tone3)``。不能把声母风格列表里的 ``x`` 和韵母风格列表里
的 ``ang2`` 跨读音拼装。

典型用法::

    from pypinyin.label_archive import LabelCase, ChannelSpec, solve

    case = LabelCase.create(
        parts=["行", "行"],
        initial=ChannelSpec.create(["x"], allowed_missing=[0, 1]),
        final=ChannelSpec.create(["ang2"], allowed_missing=[0, 1]),
        candidate_readings=["xing2", "hang2"],
    )
    result = solve(case)
    assert result.feasible
    assert [a.readings() for a in result.assignments] == [
        ["xíng", "háng"], ["háng", "xíng"]]

命令行可直接运行内置的题面短样证据套件::

    python -m pypinyin.label_archive demo --out evidence

也可以用 JSON 输入核查自定义货签::

    python -m pypinyin.label_archive check --input case.json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, replace
from typing import Any, Sequence

from pypinyin.constants import RE_HANS, Style
from pypinyin.contrib.tone_convert import to_tone
from pypinyin.core import pinyin
from pypinyin.style import convert as convert_style

INITIAL_CHANNEL = "initial"
FINAL_CHANNEL = "final"
CHANNEL_LABELS = {
    INITIAL_CHANNEL: "声母路",
    FINAL_CHANNEL: "韵调路",
}


def strict_initial(syllable_tone3: str, strict: bool = True) -> str:
    """用库的严格声母风格转换一个数字调原读音。"""
    value = convert_style(syllable_tone3, Style.INITIALS, strict, default="")
    return value or ""


def strict_final_tone3(syllable_tone3: str, strict: bool = True) -> str:
    """用库的数字调韵母风格转换一个数字调原读音。"""
    value = convert_style(
        syllable_tone3, Style.FINALS_TONE3, strict, default=""
    )
    return value or ""


@dataclass(frozen=True)
class Anchor:
    """签单补认：把某路第 ``receipt`` 条实收读数钉死到原字符位置 ``position``。"""

    receipt: int
    position: int

    def to_dict(self) -> dict[str, Any]:
        return {"receipt": self.receipt, "position": self.position}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Anchor":
        return cls(
            receipt=int(data["receipt"]), position=int(data["position"])
        )


@dataclass(frozen=True)
class ChannelSpec:
    """一路识别的输入：实收次序（空串是真实的空声母）、批准漏读位置、补认锚点。"""

    values: tuple[str, ...]
    allowed_missing: frozenset[int] = frozenset()
    anchors: tuple[Anchor, ...] = ()

    @classmethod
    def create(
        cls,
        values: Sequence[str] = (),
        allowed_missing: Sequence[int] = (),
        anchors: Sequence[Anchor | dict[str, int]] = (),
    ) -> "ChannelSpec":
        normalized_values = tuple(values)
        if any(not isinstance(value, str) for value in normalized_values):
            raise TypeError('实收读数必须是字符串；空声母用空字符串 "" 表示')
        normalized_missing = frozenset(
            int(position) for position in allowed_missing
        )
        normalized_anchors: list[Anchor] = []
        seen_positions: set[int] = set()
        for anchor in anchors:
            item = (
                anchor
                if isinstance(anchor, Anchor)
                else Anchor.from_dict(anchor)
            )
            if not (0 <= item.receipt < len(normalized_values)):
                raise ValueError(
                    "补认锚点引用的实收序号越界: "
                    f"receipt={item.receipt}, 实收条数={len(normalized_values)}"
                )
            if item.position in seen_positions:
                raise ValueError(
                    f"同一路的两个补认锚点不能落在同一位置: {item.position}"
                )
            seen_positions.add(item.position)
            normalized_anchors.append(item)
        return cls(
            values=normalized_values,
            allowed_missing=normalized_missing,
            anchors=tuple(normalized_anchors),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "values": list(self.values),
            "allowed_missing": sorted(self.allowed_missing),
            "anchors": [anchor.to_dict() for anchor in self.anchors],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChannelSpec":
        return cls.create(
            values=data.get("values", ()),
            allowed_missing=data.get("allowed_missing", ()),
            anchors=data.get("anchors", ()),
        )


@dataclass(frozen=True)
class LabelCase:
    """一条货签的完整核查输入。

    ``parts`` 是按原次序排列的原文片段：全汉字片段视为一个已分好的短语
    （整体交给 ``pinyin`` 的词表/短语库处理），非汉字片段视为未发音分隔符
    串。所有片段拼接即原标签文本，全局位置按拼接后的字符下标编号。

    ``candidate_readings`` 可选地把候选读音限定为给定的数字调音节集合
    （题面短样把“行”候选定为 ``xing2``/``hang2`` 时使用）；默认使用定版
    pypinyin 词表给出的全部多音字候选。
    """

    parts: tuple[str, ...]
    initial: ChannelSpec
    final: ChannelSpec
    strict: bool = True
    max_solutions: int = 100000
    candidate_readings: frozenset[str] | None = None

    @classmethod
    def create(
        cls,
        parts: Sequence[str],
        initial: ChannelSpec | dict[str, Any],
        final: ChannelSpec | dict[str, Any],
        strict: bool = True,
        max_solutions: int = 100000,
        candidate_readings: Sequence[str] | None = None,
    ) -> "LabelCase":
        if not parts:
            raise ValueError("parts 不能为空")
        initial_spec = (
            initial
            if isinstance(initial, ChannelSpec)
            else ChannelSpec.from_dict(initial)
        )
        final_spec = (
            final
            if isinstance(final, ChannelSpec)
            else ChannelSpec.from_dict(final)
        )
        readings = (
            frozenset(candidate_readings)
            if candidate_readings is not None
            else None
        )
        return cls(
            parts=tuple(parts),
            initial=initial_spec,
            final=final_spec,
            strict=strict,
            max_solutions=max_solutions,
            candidate_readings=readings,
        )

    @property
    def original_text(self) -> str:
        return "".join(self.parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "parts": list(self.parts),
            "initial": self.initial.to_dict(),
            "final": self.final.to_dict(),
            "strict": self.strict,
            "max_solutions": self.max_solutions,
            "candidate_readings": (
                sorted(self.candidate_readings)
                if self.candidate_readings is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LabelCase":
        return cls.create(
            parts=data["parts"],
            initial=data["initial"],
            final=data["final"],
            strict=data.get("strict", True),
            max_solutions=data.get("max_solutions", 100000),
            candidate_readings=data.get("candidate_readings"),
        )


@dataclass(frozen=True)
class ReadingOption:
    """一个原读音及其两种风格投影，全部来自同一个候选音节。"""

    tone3: str
    tone: str
    initial: str
    final_tone3: str
    initial_listed: bool
    final_listed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "tone3": self.tone3,
            "tone": self.tone,
            "initial": self.initial,
            "final_tone3": self.final_tone3,
            "initial_listed_in_style": self.initial_listed,
            "final_listed_in_style": self.final_listed,
        }


@dataclass(frozen=True)
class PositionInfo:
    """一个原字符位置及其候选读音（分隔符的 options 为空）。"""

    pos: int
    char: str
    part_index: int
    local_index: int
    part_text: str
    kind: str
    options: tuple[ReadingOption, ...] = ()

    @property
    def is_reading_position(self) -> bool:
        return self.kind == "han"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pos": self.pos,
            "char": self.char,
            "part_index": self.part_index,
            "local_index": self.local_index,
            "part_text": self.part_text,
            "kind": self.kind,
            "options": [option.to_dict() for option in self.options],
        }


class SegmentCatalog:
    """按片段原文缓存 pypinyin 单风格调用结果。

    档案中相同预切词成段重复时，同一段只分析一次；每个出现位置仍保留各自的
    片段序号、段内下标与全局位置，复查时按段的原文字位置定位。
    """

    def __init__(
        self,
        strict: bool = True,
        candidate_readings: frozenset[str] | None = None,
    ) -> None:
        self._strict = strict
        self._candidate_readings = candidate_readings
        self._cache: dict[str, tuple[tuple[ReadingOption, ...], ...]] = {}
        self.cache_misses = 0
        self.cache_hits = 0
        self.pinyin_style_calls = 0

    def analyze(
        self, segment_text: str
    ) -> tuple[tuple[ReadingOption, ...], ...]:
        cached = self._cache.get(segment_text)
        if cached is not None:
            self.cache_hits += 1
            return cached

        self.cache_misses += 1
        self.pinyin_style_calls += 3
        tone3_rows = pinyin(
            [segment_text],
            style=Style.TONE3,
            heteronym=True,
            strict=self._strict,
        )
        initial_rows = pinyin(
            [segment_text],
            style=Style.INITIALS,
            heteronym=True,
            strict=self._strict,
        )
        final_rows = pinyin(
            [segment_text],
            style=Style.FINALS_TONE3,
            heteronym=True,
            strict=self._strict,
        )

        per_character: list[tuple[ReadingOption, ...]] = []
        for local_index, char in enumerate(segment_text):
            tone3_candidates = (
                tone3_rows[local_index]
                if local_index < len(tone3_rows)
                else [char]
            )
            initial_style_list = (
                initial_rows[local_index]
                if local_index < len(initial_rows)
                else [char]
            )
            final_style_list = (
                final_rows[local_index]
                if local_index < len(final_rows)
                else [char]
            )
            options: list[ReadingOption] = []
            seen: set[tuple[str, str, str]] = set()
            for syllable in tone3_candidates:
                if (
                    self._candidate_readings is not None
                    and syllable not in self._candidate_readings
                ):
                    continue
                initial = strict_initial(syllable, self._strict)
                final_tone3 = strict_final_tone3(syllable, self._strict)
                dedup_key = (syllable, initial, final_tone3)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                try:
                    tone_form = to_tone(syllable)
                except (
                    Exception
                ):  # pragma: no cover - 库内转换对词表读音不会失败
                    tone_form = syllable
                options.append(
                    ReadingOption(
                        tone3=syllable,
                        tone=tone_form,
                        initial=initial,
                        final_tone3=final_tone3,
                        initial_listed=initial in initial_style_list,
                        final_listed=final_tone3 in final_style_list,
                    )
                )
            per_character.append(tuple(options))

        result = tuple(per_character)
        self._cache[segment_text] = result
        return result

    def stats(self) -> dict[str, int]:
        return {
            "distinct_segments": len(self._cache),
            "cache_misses": self.cache_misses,
            "cache_hits": self.cache_hits,
            "pinyin_style_calls": self.pinyin_style_calls,
        }

    def segment_index(self) -> dict[str, dict[str, Any]]:
        return {
            text: {
                "local_characters": [
                    {
                        "local_index": index,
                        "char": char,
                        "readings": [option.tone for option in options],
                    }
                    for index, (char, options) in enumerate(
                        zip(text, self._cache[text])
                    )
                ]
            }
            for text in self._cache
        }


@dataclass(frozen=True)
class Layout:
    positions: tuple[PositionInfo, ...]
    catalog: SegmentCatalog

    @property
    def reading_positions(self) -> tuple[PositionInfo, ...]:
        return tuple(
            position
            for position in self.positions
            if position.is_reading_position
        )

    def position(self, pos: int) -> PositionInfo:
        return self.positions[pos]


def build_layout(
    case: LabelCase, catalog: SegmentCatalog | None = None
) -> Layout:
    active_catalog = catalog or SegmentCatalog(
        case.strict, case.candidate_readings
    )
    positions: list[PositionInfo] = []
    global_pos = 0
    for part_index, part in enumerate(case.parts):
        if RE_HANS.match(part):
            analyzed = active_catalog.analyze(part)
            for local_index, char in enumerate(part):
                positions.append(
                    PositionInfo(
                        pos=global_pos,
                        char=char,
                        part_index=part_index,
                        local_index=local_index,
                        part_text=part,
                        kind="han",
                        options=analyzed[local_index],
                    )
                )
                global_pos += 1
        else:
            for local_index, char in enumerate(part):
                positions.append(
                    PositionInfo(
                        pos=global_pos,
                        char=char,
                        part_index=part_index,
                        local_index=local_index,
                        part_text=part,
                        kind="separator",
                    )
                )
                global_pos += 1
    return Layout(positions=tuple(positions), catalog=active_catalog)


@dataclass(frozen=True)
class PositionAssignment:
    """一个原字符位置在某条合法解释中的归属。"""

    pos: int
    char: str
    part_index: int
    local_index: int
    reading: ReadingOption
    initial_receipt: int | None
    final_receipt: int | None
    initial_missed: bool
    final_missed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "pos": self.pos,
            "char": self.char,
            "part_index": self.part_index,
            "local_index": self.local_index,
            "reading": self.reading.to_dict(),
            "initial_receipt": self.initial_receipt,
            "final_receipt": self.final_receipt,
            "initial_missed": self.initial_missed,
            "final_missed": self.final_missed,
        }


@dataclass(frozen=True)
class Assignment:
    """一条完整合法解释：每个读音位置选定一个候选读音，并给出两路对齐。"""

    positions: tuple[PositionAssignment, ...]
    initial_map: tuple[int | None, ...]
    final_map: tuple[int | None, ...]

    def readings(self) -> list[str]:
        return [item.reading.tone for item in self.positions]

    def readings_tone3(self) -> list[str]:
        return [item.reading.tone3 for item in self.positions]

    def matches(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in self.positions:
            if item.initial_receipt is not None:
                result.append(
                    {
                        "channel": INITIAL_CHANNEL,
                        "receipt_index": item.initial_receipt,
                        "position": item.pos,
                        "value": item.reading.initial,
                        "reading": item.reading.tone,
                    }
                )
            if item.final_receipt is not None:
                result.append(
                    {
                        "channel": FINAL_CHANNEL,
                        "receipt_index": item.final_receipt,
                        "position": item.pos,
                        "value": item.reading.final_tone3,
                        "reading": item.reading.tone,
                    }
                )
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "readings": self.readings(),
            "readings_tone3": self.readings_tone3(),
            "positions": [item.to_dict() for item in self.positions],
            "initial_alignment": {
                str(receipt): pos
                for receipt, pos in enumerate(self.initial_map)
                if pos is not None
            },
            "final_alignment": {
                str(receipt): pos
                for receipt, pos in enumerate(self.final_map)
                if pos is not None
            },
            "matches": self.matches(),
        }


@dataclass(frozen=True)
class Allocation:
    """两路实收读数到原位置的一组位置分配（不含同位置内的读音变体）。"""

    initial_map: tuple[int | None, ...]
    final_map: tuple[int | None, ...]
    assignments: tuple[Assignment, ...]

    def key(self) -> tuple[tuple[int | None, ...], tuple[int | None, ...]]:
        return (self.initial_map, self.final_map)

    def reading_variants(self) -> list[list[str]]:
        return [assignment.readings() for assignment in self.assignments]

    def to_dict(self) -> dict[str, Any]:
        return {
            "initial_alignment": {
                str(receipt): pos
                for receipt, pos in enumerate(self.initial_map)
                if pos is not None
            },
            "final_alignment": {
                str(receipt): pos
                for receipt, pos in enumerate(self.final_map)
                if pos is not None
            },
            "reading_variants": self.reading_variants(),
            "assignment_count": len(self.assignments),
        }


@dataclass
class SolveResult:
    case: LabelCase
    layout: Layout
    feasible: bool
    assignments: list[Assignment]
    truncated: bool

    @property
    def allocations(self) -> list[Allocation]:
        grouped: dict[
            tuple[tuple[int | None, ...], tuple[int | None, ...]],
            list[Assignment],
        ] = {}
        order: list[tuple[tuple[int | None, ...], tuple[int | None, ...]]] = []
        for assignment in self.assignments:
            key = (assignment.initial_map, assignment.final_map)
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(assignment)
        return [
            Allocation(
                initial_map=key[0],
                final_map=key[1],
                assignments=tuple(grouped[key]),
            )
            for key in order
        ]

    def determined_readings(self) -> dict[int, ReadingOption]:
        """所有合法解释在某位置读音一致时，该位置的确定读音。"""
        if not self.assignments:
            return {}
        determined: dict[int, ReadingOption] = {}
        for index, position_assignment in enumerate(
            self.assignments[0].positions
        ):
            options = {
                assignment.positions[index].reading.tone3
                for assignment in self.assignments
            }
            if len(options) == 1:
                determined[position_assignment.pos] = (
                    self.assignments[0].positions[index].reading
                )
        return determined

    def pairing_audit(self) -> list[dict[str, Any]]:
        """逐位置列出库候选读音的成对投影，便于核对跨风格拼装陷阱。"""
        audit: list[dict[str, Any]] = []
        for position in self.layout.reading_positions:
            audit.append(
                {
                    "pos": position.pos,
                    "char": position.char,
                    "part_index": position.part_index,
                    "local_index": position.local_index,
                    "candidates": [
                        option.to_dict() for option in position.options
                    ],
                }
            )
        return audit

    def to_dict(self) -> dict[str, Any]:
        determined = {
            str(pos): option.to_dict()
            for pos, option in self.determined_readings().items()
        }
        return {
            "feasible": self.feasible,
            "verdict": "相容，可归档" if self.feasible else "不相容，退件",
            "truncated": self.truncated,
            "solution_count": len(self.assignments),
            "allocation_count": len(self.allocations),
            "determined_readings": determined,
            "layout": [
                position.to_dict() for position in self.layout.positions
            ],
            "allocations": [
                allocation.to_dict() for allocation in self.allocations
            ],
            "assignments": [
                assignment.to_dict() for assignment in self.assignments
            ],
            "pairing_audit": self.pairing_audit(),
            "catalog_stats": self.layout.catalog.stats(),
        }


def _coverage_choices(
    position: PositionInfo,
    consumed: int,
    spec: ChannelSpec,
    anchor_by_position: dict[int, int],
    anchor_position_by_receipt: dict[int, int],
) -> list[tuple[str, int | None]]:
    """返回某位置对一路通道的覆盖选择：``("match", receipt_index)`` 或 ``("miss", None)``。"""
    anchored_receipt = anchor_by_position.get(position.pos)
    if anchored_receipt is not None:
        if consumed != anchored_receipt or anchored_receipt >= len(
            spec.values
        ):
            return []
        return [("match", anchored_receipt)]

    choices: list[tuple[str, int | None]] = []
    if consumed < len(spec.values):
        anchored_at = anchor_position_by_receipt.get(consumed)
        if anchored_at is None or anchored_at == position.pos:
            choices.append(("match", consumed))
    if position.pos in spec.allowed_missing:
        choices.append(("miss", None))
    return choices


def solve(
    case: LabelCase, catalog: SegmentCatalog | None = None
) -> SolveResult:
    """枚举货签的全部合法解释与位置分配。

    合法解释要求：

    1. 每路实收读数按原次序、不重复地对齐到不同原字符位置（补认锚点强制指定位置）；
    2. 未被该路对齐的读音位置必须属于该路 ``allowed_missing``；
    3. 同一位置被某路对齐时，所选候选读音的对应风格投影必须等于实收值
       （空串 ``""`` 是合法的零声母读数，不是漏读）；
    4. 两路对齐到同一位置时，两个实收值必须由同一个候选读音同时满足。
    """
    layout = build_layout(case, catalog)
    reading_positions = layout.reading_positions

    for channel, spec in (
        (INITIAL_CHANNEL, case.initial),
        (FINAL_CHANNEL, case.final),
    ):
        for anchor in spec.anchors:
            if (
                anchor.position >= len(layout.positions)
                or not layout.positions[anchor.position].is_reading_position
            ):
                raise ValueError(
                    f"{CHANNEL_LABELS[channel]}补认锚点位置 {anchor.position} "
                    "不是原标签中的汉字读音位置"
                )

    init_anchor_by_pos = {a.position: a.receipt for a in case.initial.anchors}
    final_anchor_by_pos = {a.position: a.receipt for a in case.final.anchors}
    init_anchor_pos_by_receipt = {
        a.receipt: a.position for a in case.initial.anchors
    }
    final_anchor_pos_by_receipt = {
        a.receipt: a.position for a in case.final.anchors
    }

    assignments: list[Assignment] = []
    truncated = False

    def emit(chosen: list[PositionAssignment]) -> None:
        init_map: list[int | None] = [None] * len(case.initial.values)
        final_map: list[int | None] = [None] * len(case.final.values)
        for item in chosen:
            if item.initial_receipt is not None:
                init_map[item.initial_receipt] = item.pos
            if item.final_receipt is not None:
                final_map[item.final_receipt] = item.pos
        assignments.append(
            Assignment(
                positions=tuple(chosen),
                initial_map=tuple(init_map),
                final_map=tuple(final_map),
            )
        )

    def dfs(
        index: int,
        consumed_initial: int,
        consumed_final: int,
        chosen: list[PositionAssignment],
    ) -> None:
        nonlocal truncated
        if len(assignments) >= case.max_solutions:
            truncated = True
            return
        if index == len(reading_positions):
            if consumed_initial == len(
                case.initial.values
            ) and consumed_final == len(case.final.values):
                emit(chosen)
            return

        position = reading_positions[index]
        init_choices = _coverage_choices(
            position,
            consumed_initial,
            case.initial,
            init_anchor_by_pos,
            init_anchor_pos_by_receipt,
        )
        final_choices = _coverage_choices(
            position,
            consumed_final,
            case.final,
            final_anchor_by_pos,
            final_anchor_pos_by_receipt,
        )

        for init_kind, init_receipt in init_choices:
            init_value = (
                case.initial.values[init_receipt]
                if init_kind == "match" and init_receipt is not None
                else None
            )
            for final_kind, final_receipt in final_choices:
                final_value = (
                    case.final.values[final_receipt]
                    if final_kind == "match" and final_receipt is not None
                    else None
                )
                compatible = [
                    option
                    for option in position.options
                    if (init_value is None or option.initial == init_value)
                    and (
                        final_value is None
                        or option.final_tone3 == final_value
                    )
                ]
                for option in compatible:
                    chosen.append(
                        PositionAssignment(
                            pos=position.pos,
                            char=position.char,
                            part_index=position.part_index,
                            local_index=position.local_index,
                            reading=option,
                            initial_receipt=init_receipt
                            if init_kind == "match"
                            else None,
                            final_receipt=final_receipt
                            if final_kind == "match"
                            else None,
                            initial_missed=init_kind == "miss",
                            final_missed=final_kind == "miss",
                        )
                    )
                    dfs(
                        index + 1,
                        consumed_initial + (1 if init_kind == "match" else 0),
                        consumed_final + (1 if final_kind == "match" else 0),
                        chosen,
                    )
                    chosen.pop()
                    if truncated:
                        return

    dfs(0, 0, 0, [])
    return SolveResult(
        case=case,
        layout=layout,
        feasible=bool(assignments),
        assignments=assignments,
        truncated=truncated,
    )


@dataclass(frozen=True)
class CoreAtom:
    kind: str
    channel: str
    index: int
    label: str
    value: str | None = None
    position: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "channel": self.channel,
            "index": self.index,
            "label": self.label,
            "value": self.value,
            "position": self.position,
        }


@dataclass(frozen=True)
class CoreDeletionCheck:
    atom: CoreAtom
    feasible_after_removal: bool
    assignment_count: int
    allocation_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom": self.atom.to_dict(),
            "feasible_after_removal": self.feasible_after_removal,
            "assignment_count": self.assignment_count,
            "allocation_count": self.allocation_count,
        }


@dataclass
class UnsatCore:
    core_case: LabelCase
    atoms: tuple[CoreAtom, ...]
    deletion_checks: tuple[CoreDeletionCheck, ...]
    minimal: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "core_case": self.core_case.to_dict(),
            "atoms": [atom.to_dict() for atom in self.atoms],
            "deletion_checks": [
                check.to_dict() for check in self.deletion_checks
            ],
            "minimal": self.minimal,
        }


def _remove_atom(
    case: LabelCase, kind: str, channel: str, index: int
) -> LabelCase:
    spec = getattr(case, channel)
    if kind == "receipt":
        values = tuple(
            value
            for receipt_index, value in enumerate(spec.values)
            if receipt_index != index
        )
        anchors: list[Anchor] = []
        for anchor in spec.anchors:
            if anchor.receipt == index:
                continue
            remapped = (
                anchor.receipt - 1
                if anchor.receipt > index
                else anchor.receipt
            )
            anchors.append(Anchor(receipt=remapped, position=anchor.position))
        new_spec = replace(spec, values=values, anchors=tuple(anchors))
    elif kind == "anchor":
        new_anchors = tuple(
            anchor
            for anchor_index, anchor in enumerate(spec.anchors)
            if anchor_index != index
        )
        new_spec = replace(spec, anchors=new_anchors)
    else:  # pragma: no cover
        raise ValueError(f"未知证据类型: {kind}")
    return replace(case, **{channel: new_spec})


def _atoms_of(case: LabelCase) -> list[CoreAtom]:
    atoms: list[CoreAtom] = []
    for channel in (INITIAL_CHANNEL, FINAL_CHANNEL):
        spec = getattr(case, channel)
        channel_label = CHANNEL_LABELS[channel]
        for index, value in enumerate(spec.values):
            display_value = '""（空声母）' if value == "" else value
            atoms.append(
                CoreAtom(
                    kind="receipt",
                    channel=channel,
                    index=index,
                    label=f"{channel_label}实收读数#{index}={display_value}",
                    value=value,
                )
            )
        for anchor_index, anchor in enumerate(spec.anchors):
            atoms.append(
                CoreAtom(
                    kind="anchor",
                    channel=channel,
                    index=anchor_index,
                    label=(
                        f"{channel_label}补认锚点：实收#{anchor.receipt} "
                        f"钉在原位置{anchor.position}"
                    ),
                    position=anchor.position,
                )
            )
    return atoms


def find_unsat_core(
    case: LabelCase, catalog: SegmentCatalog | None = None
) -> UnsatCore | None:
    """求一组包含实收读数与原位置限制的极小不相容证据核。

    贪心删除仍保持无解的证据原子，得到逐条删除都能恢复至少一种解释的极小核；
    随后对核内每个原子做删除复核，记录恢复出的解释数量。
    """
    if solve(case, catalog).feasible:
        return None

    current = case
    while True:
        committed = False
        for atom in _atoms_of(current):
            trial = _remove_atom(current, atom.kind, atom.channel, atom.index)
            if not solve(trial).feasible:
                current = trial
                committed = True
                break
        if not committed:
            break

    core_atoms = tuple(_atoms_of(current))
    checks: list[CoreDeletionCheck] = []
    minimal = True
    for atom in core_atoms:
        reduced = _remove_atom(current, atom.kind, atom.channel, atom.index)
        reduced_result = solve(reduced)
        check = CoreDeletionCheck(
            atom=atom,
            feasible_after_removal=reduced_result.feasible,
            assignment_count=len(reduced_result.assignments),
            allocation_count=len(reduced_result.allocations),
        )
        checks.append(check)
        if not reduced_result.feasible:
            minimal = False
    return UnsatCore(
        core_case=current,
        atoms=core_atoms,
        deletion_checks=tuple(checks),
        minimal=minimal,
    )


def render_text_report(report: dict[str, Any]) -> str:
    """把 ``build_evidence_report`` 的结果渲染成可直接阅读的中文报告。"""
    lines: list[str] = []
    lines.append("# 货签两路识别相容核查证据")
    lines.append("")
    lines.append(f"- pypinyin 版本：{report['pypinyin_version']}")
    lines.append(f"- Python：{report['python_version']}")
    lines.append(
        "- 风格约定：严格声母 `Style.INITIALS`(strict=True) + "
        "数字调韵母 `Style.FINALS_TONE3`(strict=True)，"
        "候选读音来自 `pinyin(..., Style.TONE3, heteronym=True)` 单风格调用"
    )
    lines.append("")
    for scenario in report["scenarios"]:
        lines.append(f"## {scenario['id']} · {scenario['title']}")
        lines.append("")
        lines.append(f"输入原文片段：{scenario['case']['parts']}")
        lines.append(
            "声母路实收："
            f"{_format_values(scenario['case']['initial']['values'])}"
            f"；批准漏读位置：{scenario['case']['initial']['allowed_missing']}"
            f"；补认锚点：{_format_anchors(scenario['case']['initial']['anchors'])}"
        )
        lines.append(
            "韵调路实收："
            f"{_format_values(scenario['case']['final']['values'])}"
            f"；批准漏读位置：{scenario['case']['final']['allowed_missing']}"
            f"；补认锚点：{_format_anchors(scenario['case']['final']['anchors'])}"
        )
        if scenario["case"].get("candidate_readings"):
            lines.append(
                f"短样限定候选读音：{scenario['case']['candidate_readings']}"
            )
        result = scenario["result"]
        lines.append("")
        lines.append(
            f"核查结论：**{result['verdict']}**"
            f"（合法解释 {result['solution_count']} 条，"
            f"位置分配 {result['allocation_count']} 组"
            f"{'，结果被上限截断' if result['truncated'] else ''}）"
        )
        if result["determined_readings"]:
            determined = ", ".join(
                f"位置{pos}={option['tone']}({option['tone3']},"
                f"声母{option['initial']!r},韵调{option['final_tone3']})"
                for pos, option in sorted(
                    result["determined_readings"].items(),
                    key=lambda kv: int(kv[0]),
                )
            )
            lines.append(f"确定读音：{determined}")
        if result["allocations"]:
            lines.append("")
            lines.append("位置分配：")
            for index, allocation in enumerate(result["allocations"], start=1):
                init_map = allocation["initial_alignment"]
                final_map = allocation["final_alignment"]
                init_desc = (
                    ", ".join(
                        f"声母实收#{receipt}→原位置{pos}"
                        for receipt, pos in sorted(
                            init_map.items(), key=lambda kv: int(kv[0])
                        )
                    )
                    or "（无声母实收对齐）"
                )
                final_desc = (
                    ", ".join(
                        f"韵调实收#{receipt}→原位置{pos}"
                        for receipt, pos in sorted(
                            final_map.items(), key=lambda kv: int(kv[0])
                        )
                    )
                    or "（无韵调实收对齐）"
                )
                lines.append(f"  {index}. {init_desc}；{final_desc}")
                for variant in allocation["reading_variants"]:
                    lines.append(f"     读音序列：{' / '.join(variant)}")
        if scenario.get("core"):
            core = scenario["core"]
            lines.append("")
            lines.append("无解证据核（共同导致无解的实收读数与位置限制）：")
            for atom in core["atoms"]:
                lines.append(f"  - {atom['label']}")
            lines.append("  删除复核（删一条能否恢复解释）：")
            for check in core["deletion_checks"]:
                atom_label = check["atom"]["label"]
                if check["feasible_after_removal"]:
                    lines.append(
                        f"  - 删除「{atom_label}」→ 恢复相容："
                        f"{check['assignment_count']} 条解释 / "
                        f"{check['allocation_count']} 组位置分配"
                    )
                else:
                    lines.append(f"  - 删除「{atom_label}」→ 仍无解")
        if scenario.get("note"):
            lines.append("")
            lines.append(f"说明：{scenario['note']}")
        lines.append("")
    if report.get("segment_archive"):
        archive = report["segment_archive"]
        lines.append("## 档案段重复复查（同一段只分析一次）")
        lines.append("")
        lines.append(f"档案片段序列：{archive['archive_parts']}")
        lines.append(
            f"整段核查：feasible={archive['solve_feasible']}，"
            f"解释数={archive['solve_assignment_count']}，"
            f"确定读音序列：{' / '.join(archive['solve_readings'])}"
        )
        lines.append(f"目录统计：{archive['catalog_stats']}")
        lines.append("")
        lines.append(
            "| 预切段原文 | 段内字位置→候选读音 | 出现处（片段序号/全局位置） |"
        )
        lines.append("|---|---|---|")
        for entry in archive["segments"]:
            readings_desc = "；".join(
                f"[{item['local_index']}]{item['char']}="
                f"{'/'.join(item['readings']) or '分隔符'}"
                for item in entry["local_characters"]
            )
            occurrences = "；".join(
                f"片段{occ['part_index']} 全局位置{occ['global_positions']}"
                for occ in entry["occurrences"]
            )
            lines.append(
                f"| `{entry['segment']}` | {readings_desc} | {occurrences} |"
            )
        lines.append("")
    lines.append("## 复现命令")
    lines.append("")
    lines.append("```bash")
    lines.append(
        ".venv/bin/python -m pytest tests/test_label_archive.py "
        '-o addopts="" -q'
    )
    lines.append(
        ".venv/bin/python -m pypinyin.label_archive demo --out evidence"
    )
    lines.append(
        ".venv/bin/python -m pypinyin.label_archive check "
        "--input evidence/example_xingxing_case.json"
    )
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def _format_values(values: Sequence[str]) -> str:
    return "[" + ", ".join(repr(value) for value in values) + "]"


def _format_anchors(anchors: Sequence[dict[str, Any]]) -> str:
    if not anchors:
        return "[]"
    return (
        "["
        + ", ".join(
            f"实收#{anchor['receipt']}→位置{anchor['position']}"
            for anchor in anchors
        )
        + "]"
    )


def canonical_scenarios() -> list[dict[str, Any]]:
    """题面短样与验收点的固定夹具（测试与证据报告共用同一来源）。"""
    xinghang = ["xing2", "hang2"]
    scenarios: list[dict[str, Any]] = [
        {
            "id": "S1",
            "title": "单行「行」：声母 x 与韵调 ang2 分属两个读音，不能交",
            "case": LabelCase.create(
                parts=["行"],
                initial=ChannelSpec.create(["x"]),
                final=ChannelSpec.create(["ang2"]),
                candidate_readings=xinghang,
            ),
            "expect_feasible": False,
            "note": (
                "`x` 单独出现在本字严格声母风格列表 `['x','h']`，"
                "`ang2` 单独出现在数字调韵母风格列表 `['ing2','ang2',...]`，"
                "但候选读音 xíng 的成对投影是 (x, ing2)，háng 是 (h, ang2)，"
                "不存在同时满足 (x, ang2) 的同一读音，故退件。"
            ),
        },
        {
            "id": "S2",
            "title": "把韵调改成 ing2：同一读音 xíng 被唯一确认",
            "case": LabelCase.create(
                parts=["行"],
                initial=ChannelSpec.create(["x"]),
                final=ChannelSpec.create(["ing2"]),
                candidate_readings=xinghang,
            ),
            "expect_feasible": True,
            "expect_determined": {"0": "xíng"},
            "note": "位置 0 的成对约束 (x, ing2) 只命中 xíng（xing2），读音确定。",
        },
        {
            "id": "S3",
            "title": "「行行」：声母只收 x、韵调只收 ang2，两路均可漏任一位置",
            "case": LabelCase.create(
                parts=["行", "行"],
                initial=ChannelSpec.create(["x"], allowed_missing=[0, 1]),
                final=ChannelSpec.create(["ang2"], allowed_missing=[0, 1]),
                candidate_readings=xinghang,
            ),
            "expect_feasible": True,
            "expect_reading_sequences": [["xíng", "háng"], ["háng", "xíng"]],
            "note": (
                "恰好两份位置分配：x 与 ang2 必须落在不同原字；"
                "两个重复的「行」按各自原位置独立取读，不会合并成一次读。"
            ),
        },
        {
            "id": "S4",
            "title": "签单补认把两路钉在同一原位置：退件",
            "case": LabelCase.create(
                parts=["行", "行"],
                initial=ChannelSpec.create(
                    ["x"],
                    allowed_missing=[0, 1],
                    anchors=[{"receipt": 0, "position": 0}],
                ),
                final=ChannelSpec.create(
                    ["ang2"],
                    allowed_missing=[0, 1],
                    anchors=[{"receipt": 0, "position": 0}],
                ),
                candidate_readings=xinghang,
            ),
            "expect_feasible": False,
            "note": (
                "补认要求位置 0 同时产出声母 x 与韵调 ang2，"
                "而该位置只有 xíng/háng 两个候选，成对约束无解，应退件。"
            ),
            "core": True,
        },
        {
            "id": "S5",
            "title": "合法空声母被实际收到：「安」的空串读数参与对齐",
            "case": LabelCase.create(
                parts=["安"],
                initial=ChannelSpec.create([""]),
                final=ChannelSpec.create(["an1"]),
            ),
            "expect_feasible": True,
            "expect_determined": {"0": "ān"},
            "note": (
                '声母路实收列表含空字符串 `""`，它是零声母读音 ān 的严格声母输出，'
                "作为一条真实实收读数对齐到位置 0（该位置 initial_missed=False），"
                "而不是被当成漏位。"
            ),
        },
        {
            "id": "S5b",
            "title": "未发音分隔符与空声母是两回事：「，安」",
            "case": LabelCase.create(
                parts=["，", "安"],
                initial=ChannelSpec.create([""]),
                final=ChannelSpec.create(["an1"]),
            ),
            "expect_feasible": True,
            "expect_match_position": 1,
            "note": (
                "全局位置 0 是分隔符「，」（非读音位置，不参与对齐）；"
                '合法空声母读数 `""` 与 an1 对齐到汉字「安」所在的全局位置 1。'
            ),
        },
        {
            "id": "S6",
            "title": "三条读数 x、x、ang2 共同不相容，删一条即恢复解释",
            "case": LabelCase.create(
                parts=["行", "行"],
                initial=ChannelSpec.create(["x", "x"], allowed_missing=[0, 1]),
                final=ChannelSpec.create(["ang2"], allowed_missing=[0, 1]),
                candidate_readings=xinghang,
            ),
            "expect_feasible": False,
            "core": True,
            "note": (
                "两条声母 x 按原次序强制占据两个「行」位置（均为 xíng），"
                "而 ang2 要求某个位置取 háng；三条实收读数与“两路可漏任一位置”"
                "的限制共同导致无解。删除任意一条读数后至少恢复一种解释。"
            ),
        },
        {
            "id": "S7",
            "title": "档案预切短语成段：固定词表定读 + 段重复只分析一次",
            "case": LabelCase.create(
                parts=["行李", "银行"],
                initial=ChannelSpec.create(["x", "l", "", "h"]),
                final=ChannelSpec.create(["ing2", "i3", "in2", "ang2"]),
            ),
            "expect_feasible": True,
            "expect_reading_sequences": [["xíng", "lǐ", "yín", "háng"]],
            "note": (
                "「行李」由短语库定读 xíng/lǐ，「银行」定读 yín/háng；"
                "「银」yín 的严格声母是空串，证明多字短语中同样存在合法空声母。"
            ),
        },
    ]
    return scenarios


def build_evidence_report() -> dict[str, Any]:
    import pypinyin

    report: dict[str, Any] = {
        "pypinyin_version": getattr(pypinyin, "__version__", "unknown"),
        "python_version": sys.version.split()[0],
        "scenarios": [],
        "segment_archive": None,
    }

    archive_parts = ["行", "行李", "行", "银行", "行"]
    archive_case = LabelCase.create(
        parts=archive_parts,
        initial=ChannelSpec.create(["x", "x", "l", "h", "", "h", "x"]),
        final=ChannelSpec.create(
            ["ing2", "ing2", "i3", "ang2", "in2", "ang2", "ing2"]
        ),
    )
    archive_catalog = SegmentCatalog(strict=True)
    archive_result = solve(archive_case, catalog=archive_catalog)

    for scenario in canonical_scenarios():
        case = scenario["case"]
        result = solve(case)
        entry: dict[str, Any] = {
            "id": scenario["id"],
            "title": scenario["title"],
            "note": scenario.get("note"),
            "case": case.to_dict(),
            "result": result.to_dict(),
        }
        if scenario.get("core"):
            core = find_unsat_core(case)
            entry["core"] = core.to_dict() if core is not None else None
        report["scenarios"].append(entry)

    occurrence_index: dict[str, list[dict[str, Any]]] = {}
    for part_index, part in enumerate(archive_parts):
        start = sum(len(item) for item in archive_parts[:part_index])
        occurrence_index.setdefault(part, []).append(
            {
                "part_index": part_index,
                "global_positions": list(range(start, start + len(part))),
            }
        )
    segments = []
    for segment_text, local_index in archive_catalog.segment_index().items():
        segments.append(
            {
                "segment": segment_text,
                "local_characters": local_index["local_characters"],
                "occurrences": occurrence_index.get(segment_text, []),
            }
        )
    report["segment_archive"] = {
        "archive_parts": archive_parts,
        "expected_readings": [
            "xíng",
            "xíng",
            "lǐ",
            "háng",
            "yín",
            "háng",
            "xíng",
        ],
        "solve_feasible": archive_result.feasible,
        "solve_readings": archive_result.assignments[0].readings()
        if archive_result.assignments
        else [],
        "solve_assignment_count": len(archive_result.assignments),
        "catalog_stats": archive_catalog.stats(),
        "segments": segments,
    }
    return report


def write_evidence(
    out_dir: str, report: dict[str, Any] | None = None
) -> tuple[str, str, dict[str, Any]]:
    import os

    os.makedirs(out_dir, exist_ok=True)
    if report is None:
        report = build_evidence_report()
    json_path = os.path.join(out_dir, "label_archive_evidence.json")
    md_path = os.path.join(out_dir, "label_archive_evidence.md")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(render_text_report(report))
    return json_path, md_path, report


def cli_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pypinyin.label_archive",
        description="货签两路（严格声母 + 数字调韵母）识别相容核查",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_parser = subparsers.add_parser(
        "demo", help="运行题面短样证据套件并写出报告"
    )
    demo_parser.add_argument(
        "--out", default="evidence", help="证据输出目录（默认 evidence）"
    )

    check_parser = subparsers.add_parser(
        "check", help="按 JSON 输入核查一条货签"
    )
    check_parser.add_argument(
        "--input", required=True, help="LabelCase JSON 文件路径"
    )

    args = parser.parse_args(argv)
    if args.command == "demo":
        json_path, md_path, report = write_evidence(args.out)
        print(render_text_report(report))
        print(f"[evidence] JSON: {json_path}")
        print(f"[evidence] Markdown: {md_path}")
        return 0

    with open(args.input, "r", encoding="utf-8") as handle:
        case = LabelCase.from_dict(json.load(handle))
    result = solve(case)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.feasible else 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
