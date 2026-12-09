"""补账请求 / 结果的 Ion 协议层。

请求（文本或二进制 Ion 均可）：

````ion
backfill_request::{
  request_id: "R1",
  period: "2026-11",
  submitted_at: 2026-12-09T10:00:00Z,
  required: [ line::{ ... } ],
  option_groups: [
    option_group::{
      group_id: "G1",
      options: [ option::{ option_id: "O1", fee: 2.00, lines: [ line::{ ... } ] } ]
    }
  ]
}
````
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from .ionio import (
    annotations_of,
    canonical_fingerprint,
    dump_one,
    ion_list,
    ion_struct,
    is_binary,
    is_struct,
    load_one,
)
from .model import BackfillRequest, Line, Option, OptionGroup, validate_line_relations


def parse_line_ion(raw: Any, voucher_id: str = "") -> Line:
    from .model import parse_line

    return parse_line(raw, voucher_id or str(raw.get("voucher_id", "")))


def parse_request(data: bytes | str | dict) -> BackfillRequest:
    if isinstance(data, (bytes, str)):
        raw = load_one(data)
    else:
        raw = data
    if not is_struct(raw) or "backfill_request" not in annotations_of(raw):
        raise ValueError("请求必须是带 backfill_request 注解的 Ion struct")
    request_id = str(raw["request_id"])
    period = str(raw["period"])
    required = tuple(parse_line_ion(item) for item in raw["required"])
    groups: list[OptionGroup] = []
    for group_raw in raw.get("option_groups", []) or []:
        options = tuple(
            Option(
                option_id=str(opt["option_id"]),
                fee=opt["fee"],
                lines=tuple(parse_line_ion(item) for item in opt["lines"]),
            )
            for opt in group_raw["options"]
        )
        groups.append(OptionGroup(group_id=str(group_raw["group_id"]), options=options))
    submitted_at = raw.get("submitted_at")
    request = BackfillRequest(
        request_id=request_id,
        period=period,
        required=required,
        option_groups=tuple(groups),
        submitted_at=None if submitted_at is None else str(submitted_at),
    )
    all_lines: list[Line] = list(required)
    for group in groups:
        for option in group.options:
            all_lines.extend(option.lines)
    seen: set[str] = set()
    duplicates: list[str] = []
    for line in all_lines:
        if line.line_id in seen and line.line_id not in duplicates:
            duplicates.append(line.line_id)
        seen.add(line.line_id)
    if duplicates:
        raise ValueError(f"补单内 line_id 重复: {sorted(duplicates)}")
    validate_line_relations(tuple(all_lines), context_id=request_id)
    object.__setattr__(request, "fingerprint", canonical_fingerprint(raw))
    return request


def line_to_ion(line: Line) -> Any:
    return line.to_ion()


def entry_to_ion(record: "EntryRecord") -> Any:
    pairs = [
        ("line_id", record.line.line_id),
        ("voucher_id", record.line.voucher_id),
        ("store", record.line.store),
        ("category", record.line.category),
        ("approved", record.line.approved),
        ("actual", record.line.actual),
        ("fee", record.line.fee),
        ("reversal_of", record.line.reversal_of),
        ("corrects", record.line.corrects),
        ("delta", record.delta),
        ("balance_after", record.balance_after),
        ("request_id", record.request_id),
        ("version", record.version),
        ("posted_at", record.posted_at),
        ("fingerprint", record.fingerprint),
    ]
    return ion_struct(("entry",), pairs)


def balance_to_ion(store: str, category: str, amount: Decimal) -> Any:
    return ion_struct(("balance",), [
        ("store", store),
        ("category", category),
        ("amount", amount),
    ])


def result_to_ion(
    plan: Plan,
    posted: tuple["EntryRecord", ...],
    version: int,
    idempotent_replay: bool,
) -> Any:
    balances = [
        balance_to_ion(store, category, amount)
        for (store, category), amount in sorted(plan.projected_balances.items())
    ]
    violations = [
        ion_struct(("violation",), [
            ("store", violation.account[0]),
            ("category", violation.account[1]),
            ("final_balance", violation.final_balance),
            ("shortfall", violation.shortfall),
        ])
        for violation in plan.violations
    ]
    blocks = [
        ion_struct(("block",), [
            ("line_id", block.line_id),
            ("store", block.account[0]),
            ("category", block.account[1]),
            ("balance_before", block.balance_before),
            ("requested_delta", block.requested_delta),
            ("reason", block.reason),
        ])
        for block in plan.blocks
    ]
    pairs = [
        ("request_id", plan.request_id),
        ("status", plan.status.value),
        ("total_fee", plan.total_fee),
        ("version", version),
        ("idempotent_replay", idempotent_replay),
        ("posting_sequence", ion_list(values=plan.posting_sequence)),
        ("chosen_options", ion_list(values=plan.chosen_options)),
        ("projected_balances", ion_list(values=balances)),
        ("violations", ion_list(values=violations)),
        ("blocks", ion_list(values=blocks)),
        ("posted", ion_list(values=[entry_to_ion(entry) for entry in posted])),
        ("detail", plan.detail),
    ]
    return ion_struct(("backfill_result",), pairs)


def dump_result(result: Any, binary: bool) -> bytes:
    return dump_one(result, binary=binary)


def decode(data: bytes | str) -> Any:
    return load_one(data)


def supports_binary(data: bytes | str) -> bool:
    return is_binary(data)
