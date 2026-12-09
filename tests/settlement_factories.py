"""结算服务测试用 Ion 文本夹具工厂。"""

from __future__ import annotations

from decimal import Decimal


def line_text(
    line_id: str,
    store: str,
    category: str,
    actual: str,
    *,
    voucher_id: str = "V1",
    approved: str | None = "null.decimal",
    fee: str = "1.00",
    reversal_of: str | None = None,
    corrects: str | None = None,
) -> str:
    reversal = "null.string" if reversal_of is None else f'"{reversal_of}"'
    correct = "null.string" if corrects is None else f'"{corrects}"'
    approved_value = "null.decimal" if approved is None else approved
    return (
        f'line::{{ line_id:"{line_id}", voucher_id:"{voucher_id}", '
        f'store:"{store}", category:"{category}", approved:{approved_value}, '
        f'actual:{actual}, fee:{fee}, reversal_of:{reversal}, corrects:{correct} }}'
    )


def voucher_text(
    voucher_id: str,
    rows: list[dict],
    *,
    period: str = "2026-11",
    store_subtotals: dict[str, str] | None = None,
    category_subtotals: dict[str, str] | None = None,
) -> str:
    lines = ",\n    ".join(
        line_text(
            row["line_id"],
            row["store"],
            row["category"],
            row["actual"],
            voucher_id=voucher_id,
            approved=row.get("approved"),
            fee=row.get("fee", "1.00"),
            reversal_of=row.get("reversal_of"),
            corrects=row.get("corrects"),
        )
        for row in rows
    )

    def totals(key: str, overrides: dict[str, str] | None) -> str:
        if overrides is not None:
            merged = overrides
        else:
            # 直接以首笔值入账，避免与 Decimal('0') 相加时丢掉负零与分位。
            acc: dict[str, Decimal] = {}
            for row in rows:
                name = row[key]
                amount = Decimal(row["actual"])
                if name not in acc:
                    acc[name] = amount
                else:
                    acc[name] = acc[name] + amount
            merged = {name: str(value) for name, value in sorted(acc.items())}
        body = ", ".join(f'{name}: {value}' for name, value in sorted(merged.items()))
        return f"signed::{{ {body} }}"

    return f'''voucher::{{
  voucher_id: "{voucher_id}",
  period: "{period}",
  received_at: 2026-12-01T10:00:00Z,
  store_subtotals: {totals("store", store_subtotals)},
  category_subtotals: {totals("category", category_subtotals)},
  lines: [
    {lines}
  ]
}}'''


def request_text(
    request_id: str,
    required: list[str],
    *,
    period: str = "2026-11",
    option_groups: list[str] | None = None,
) -> str:
    groups = ""
    if option_groups:
        groups = ",\n  option_groups: [\n    " + ",\n    ".join(option_groups) + "\n  ]"
    return f'''backfill_request::{{
  request_id: "{request_id}",
  period: "{period}",
  submitted_at: 2026-12-09T10:00:00Z,
  required: [
    {", ".join(required)}
  ]{groups}
}}'''


def option_group_text(group_id: str, options: list[dict]) -> str:
    parts = []
    for option in options:
        lines = ", ".join(option["lines"])
        parts.append(
            f'option::{{ option_id:"{option["option_id"]}", fee:{option["fee"]}, lines:[ {lines} ] }}'
        )
    return f'option_group::{{ group_id:"{group_id}", options:[ {", ".join(parts)} ] }}'
