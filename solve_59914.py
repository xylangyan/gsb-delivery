import datetime
import itertools
import json
from decimal import Decimal
from pathlib import Path

from beancount import loader
from beancount.core import data
from beancount.core.amount import Amount
from beancount.ops import balance as balance_check

ROOT = Path(__file__).resolve().parent
ORIGINAL_PATH = ROOT / "GSB1109-PERSONAL-59914.original.beancount"
REGISTRY_PATH = ROOT / "correction_vouchers.json"
FINAL_PATH = ROOT / "GSB1109-PERSONAL-59914.beancount"
REPORT_PATH = ROOT / "solution_report.json"
CURRENCY = "CNY"


def format_cents(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def load_registry():
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def amount_choices(voucher):
    spec = voucher["allowed_amount_cents"]
    if spec["type"] == "fixed":
        values = [spec["value"]]
    else:
        values = list(range(spec["min"], spec["max"] + 1))
    return [None] + values


def make_correction_transaction(voucher, cents, line_number):
    amount = Amount(Decimal(cents).scaleb(-2), CURRENCY)
    meta = data.new_metadata(str(REGISTRY_PATH), line_number)
    meta["correction_id"] = voucher["id"]
    meta["amount_cents"] = cents

    postings = [
        data.Posting(
            account=voucher["debit_account"],
            units=amount,
            cost=None,
            price=None,
            flag=None,
            meta=None,
        ),
        data.Posting(
            account=voucher["credit_account"],
            units=-amount,
            cost=None,
            price=None,
            flag=None,
            meta=None,
        ),
    ]
    return data.Transaction(
        meta=meta,
        date=datetime.date.fromisoformat(voucher["date"]),
        flag="*",
        payee=None,
        narration=f"Registered correction {voucher['id']}: {voucher['direction_zh']}",
        tags=frozenset({"correction"}),
        links=frozenset(),
        postings=postings,
    )


def error_to_dict(error):
    source = getattr(error, "source", None) or {}
    return {
        "type": type(error).__name__,
        "message": error.message,
        "filename": source.get("filename"),
        "lineno": source.get("lineno"),
    }


def evaluate_transactions(base_entries, options_map, extra_transactions):
    entries = sorted(base_entries + extra_transactions, key=data.entry_sortkey)
    _, errors = balance_check.check(entries, options_map)
    return [error_to_dict(error) for error in errors]


def assignment_transactions(registry, assignment):
    transactions = []
    for line_number, voucher in enumerate(registry["vouchers"], start=200):
        cents = assignment[voucher["id"]]
        if cents is not None:
            transactions.append(make_correction_transaction(voucher, cents, line_number))
    return transactions


def evaluate_assignment(base_entries, options_map, registry, assignment):
    return evaluate_transactions(
        base_entries,
        options_map,
        assignment_transactions(registry, assignment),
    )


def render_final_ledger(registry, best):
    original_text = ORIGINAL_PATH.read_text(encoding="utf-8").rstrip()
    vouchers_by_id = {voucher["id"]: voucher for voucher in registry["vouchers"]}
    lines = [
        "",
        "; ===== Selected registered correction vouchers =====",
        f"; Optimized by solve_59914.py: total_abs_cents={best['total_abs_cents']}, used_count={best['used_count']}.",
        "; Only the selected credentials are appended; the sealed original above is unchanged.",
    ]
    for selected in best["selected"]:
        voucher = vouchers_by_id[selected["id"]]
        amount_text = format_cents(selected["amount_cents"])
        lines.extend(
            [
                f'{voucher["date"]} * "Correction {voucher["id"]}: {voucher["direction_zh"]}" #correction',
                f'  correction_id: "{voucher["id"]}"',
                '  registry: "correction_vouchers.json"',
                f'  amount_cents: {selected["amount_cents"]}',
                f'  allowed_scope: "{voucher["direction_zh"]}"',
                f'  {voucher["debit_account"]} {amount_text} {CURRENCY}',
                f'  {voucher["credit_account"]} -{amount_text} {CURRENCY}',
                "",
            ]
        )
    FINAL_PATH.write_text(original_text + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def build_counterfactuals(base_entries, options_map, registry):
    no_cv01 = {voucher["id"]: None for voucher in registry["vouchers"]}
    no_cv01["CV-02"] = 200
    withdraw_substitute = evaluate_assignment(
        base_entries, options_map, registry, no_cv01
    )

    cv04_instead_of_cv03 = {voucher["id"]: None for voucher in registry["vouchers"]}
    cv04_instead_of_cv03["CV-01"] = 200
    cv04_instead_of_cv03["CV-04"] = 300
    cv04_alternative_errors = evaluate_assignment(
        base_entries, options_map, registry, cv04_instead_of_cv03
    )

    illegal_jan2_outside = make_correction_transaction(
        {
            "id": "HYP-JAN2-OUTSIDE-A",
            "date": "2026-01-02",
            "debit_account": "Assets:Cash:A",
            "credit_account": "Equity:Archive:OutsideCorrections",
            "direction_zh": "Hypothetical outside-to-A injection on January 2",
        },
        200,
        900,
    )
    illegal_jan2_errors = evaluate_transactions(
        base_entries, options_map, [illegal_jan2_outside]
    )

    illegal_jan2_with_cv03 = [
        illegal_jan2_outside,
        make_correction_transaction(registry["vouchers"][2], 300, 901),
    ]
    illegal_jan2_with_cv03_errors = evaluate_transactions(
        base_entries, options_map, illegal_jan2_with_cv03
    )

    return {
        "withdraw_CV01_use_January3_CV02_only": {
            "assignment": no_cv01,
            "native_balance_errors": withdraw_substitute,
        },
        "use_CV04_on_January5_instead_of_CV03": {
            "assignment": cv04_instead_of_cv03,
            "native_balance_errors": cv04_alternative_errors,
        },
        "illegal_outside_to_A_on_January2": {
            "violated_permission": "CV-01 allows only B-to-A on 2026-01-02; CV-02 allows outside-to-A only on 2026-01-03.",
            "native_balance_errors": illegal_jan2_errors,
        },
        "illegal_jan2_outside_plus_CV03": {
            "native_balance_errors": illegal_jan2_with_cv03_errors,
        },
    }


def main():
    registry = load_registry()
    loader.initialize(use_cache=False)
    base_entries, base_errors, options_map = loader.load_file(str(ORIGINAL_PATH))

    unexpected_base_errors = [
        error_to_dict(error)
        for error in base_errors
        if type(error).__name__ != "BalanceError"
    ]
    if unexpected_base_errors:
        raise SystemExit(
            "Original ledger has non-Balance errors: "
            + json.dumps(unexpected_base_errors, ensure_ascii=False, indent=2)
        )

    choice_lists = [amount_choices(voucher) for voucher in registry["vouchers"]]
    feasible = []
    total_assignments = 0

    for assignment_values in itertools.product(*choice_lists):
        total_assignments += 1
        assignment = {
            voucher["id"]: cents
            for voucher, cents in zip(registry["vouchers"], assignment_values)
        }
        errors = evaluate_assignment(base_entries, options_map, registry, assignment)
        if not errors:
            selected = [
                {"id": voucher["id"], "amount_cents": assignment[voucher["id"]]}
                for voucher in registry["vouchers"]
                if assignment[voucher["id"]] is not None
            ]
            feasible.append(
                {
                    "selected": selected,
                    "total_abs_cents": sum(item["amount_cents"] for item in selected),
                    "used_count": len(selected),
                    "assignment": assignment,
                }
            )

    feasible.sort(
        key=lambda solution: (
            solution["total_abs_cents"],
            solution["used_count"],
            [item["id"] for item in solution["selected"]],
        )
    )
    if not feasible:
        raise SystemExit("No registered voucher combination satisfies all Balance checks.")

    best = feasible[0]
    expected_ids = ["CV-01", "CV-03"]
    actual_ids = [item["id"] for item in best["selected"]]
    if actual_ids != expected_ids or [
        item["amount_cents"] for item in best["selected"]
    ] != [200, 300]:
        raise SystemExit(f"Unexpected optimum: {best}")

    counterfactuals = build_counterfactuals(base_entries, options_map, registry)
    report = {
        "question_id": registry["question_id"],
        "load_strategy": "Load the read-only original once with native Beancount; enumerate combinations in memory and call beancount.ops.balance.check on sorted entries.",
        "total_assignments": total_assignments,
        "feasible_count": len(feasible),
        "feasible_solutions": [
            {
                "selected": solution["selected"],
                "total_abs_cents": solution["total_abs_cents"],
                "used_count": solution["used_count"],
            }
            for solution in feasible
        ],
        "optimal": {
            "selected": best["selected"],
            "total_abs_cents": best["total_abs_cents"],
            "used_count": best["used_count"],
        },
        "counterfactuals": counterfactuals,
        "base_balance_errors_before_corrections": [
            error_to_dict(error) for error in base_errors
        ],
    }
    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    render_final_ledger(registry, best)

    print(
        json.dumps(
            {
                "total_assignments": total_assignments,
                "feasible_count": len(feasible),
                "optimal": best["selected"],
                "total_abs_cents": best["total_abs_cents"],
                "used_count": best["used_count"],
                "final_ledger": str(FINAL_PATH.relative_to(ROOT)),
                "report": str(REPORT_PATH.relative_to(ROOT)),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
