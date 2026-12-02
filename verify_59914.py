import json
import subprocess
from decimal import Decimal
from pathlib import Path

from beancount import loader
from beancount.core import account as account_module
from beancount.core import data
from beancount.core import flags
from beancount.core import realization

ROOT = Path(__file__).resolve().parent
FINAL_PATH = ROOT / "GSB1109-PERSONAL-59914.beancount"
ORIGINAL_PATH = ROOT / "GSB1109-PERSONAL-59914.original.beancount"
REPORT_PATH = ROOT / "balance_mapping.json"
MARKDOWN_PATH = ROOT / "VERIFICATION.md"
CENT = Decimal(100)


def cents_from_number(number):
    return int((number * CENT).to_integral_value())


def run_native_check():
    command = [
        str(ROOT / ".venv" / "bin" / "bean-check"),
        "--no-cache",
        "--json",
        str(FINAL_PATH),
    ]
    process = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
    try:
        payload = json.loads(process.stdout) if process.stdout.strip() else {"errors": []}
    except json.JSONDecodeError:
        payload = {"errors": [], "raw_stdout": process.stdout, "raw_stderr": process.stderr}
    return process.returncode, payload


def replay_balances(entries):
    ordered = sorted(entries, key=data.entry_sortkey)
    root = realization.RealAccount("")
    results = []
    processed_transactions = []

    for entry in ordered:
        if isinstance(entry, data.Transaction):
            for posting in entry.postings:
                real_account = realization.get_or_create(root, posting.account)
                real_account.balance.add_position(posting)
            processed_transactions.append(entry)

        elif isinstance(entry, data.Balance):
            real_account = realization.get(root, entry.account)
            subtree = realization.compute_balance(real_account, leaf_only=False)
            units = subtree.get_currency_units(entry.amount.currency)
            expected_cents = cents_from_number(entry.amount.number)
            actual_cents = cents_from_number(units.number)

            correction_effects = []
            pad_effects = []
            matcher = account_module.parent_matcher(entry.account)

            for transaction in processed_transactions:
                correction_id = transaction.meta.get("correction_id")
                pad_voucher_id = transaction.meta.get("voucher_id")
                if correction_id is None and transaction.flag != flags.FLAG_PADDING:
                    continue

                matching_postings = [
                    posting
                    for posting in transaction.postings
                    if matcher(posting.account)
                    and posting.units.currency == entry.amount.currency
                ]
                if not matching_postings:
                    continue

                delta_cents = sum(
                    (cents_from_number(posting.units.number) for posting in matching_postings),
                    Decimal(0),
                )
                leg_summary = [
                    {
                        "account": posting.account,
                        "delta_cents": cents_from_number(posting.units.number),
                    }
                    for posting in matching_postings
                ]
                effect = {
                    "id": correction_id or pad_voucher_id,
                    "kind": "correction" if correction_id else "pad",
                    "date": transaction.date.isoformat(),
                    "delta_cents": int(delta_cents),
                    "matching_legs": leg_summary,
                }
                if correction_id:
                    correction_effects.append(effect)
                else:
                    pad_effects.append(effect)

            results.append(
                {
                    "assertion_id": entry.meta.get("assertion_id"),
                    "date": entry.date.isoformat(),
                    "account": entry.account,
                    "currency": entry.amount.currency,
                    "expected_cents": expected_cents,
                    "actual_cents": actual_cents,
                    "passed_exact": actual_cents == expected_cents,
                    "source_location": f"{Path(entry.meta['filename']).name}:{entry.meta['lineno']}",
                    "correction_effects": correction_effects,
                    "pad_effects": pad_effects,
                }
            )

    return results


def required_correction_ids(entries, balance_results, selected_ids):
    dependency_map = {}
    for removed_id in selected_ids:
        reduced_entries = [
            entry
            for entry in entries
            if not (
                isinstance(entry, data.Transaction)
                and entry.meta.get("correction_id") == removed_id
            )
        ]
        reduced_results = replay_balances(reduced_entries)
        for original, reduced in zip(balance_results, reduced_results):
            key = original["assertion_id"]
            dependency_map.setdefault(key, [])
            if not reduced["passed_exact"] and original["passed_exact"]:
                dependency_map[key].append(removed_id)
    return dependency_map


def build_markdown(mapping, check_returncode, check_payload):
    lines = [
        "# GSB1109-PERSONAL-59914 Verification",
        "",
        f"Native `bean-check --no-cache --json` exit code: `{check_returncode}`; errors: `{len(check_payload.get('errors', []))}`.",
        "The delivered ledger uses `option \"tolerance_multiplier\" \"0\"`, so CNY Balance assertions are exact to the integer cent.",
        "",
        "**Selected vouchers**",
        "",
        "- `CV-01` — 2026-01-02, `Assets:Cash:B -> Assets:Cash:A`, 200 cents (2.00 CNY).",
        "- `CV-03` — 2026-01-04, `Equity:Archive:OutsideCorrections -> Assets:Cash:B`, 300 cents (3.00 CNY).",
        "- Total absolute amount: 500 cents; voucher count: 2. The only other strict-feasible combination adds unused `CV-04` for another 300 cents and 1 voucher.",
        "",
        "> Tolerance note: Beancount's default Balance tolerance for a two-decimal CNY assertion is one cent (`0.01 CNY`, inclusive). With the default policy, `CV-01=199` cents plus `CV-03=300` cents would also pass at 499 cents. This archive requires exact integer-cent equality and the registered optimum is explicitly 200 plus 300 cents, so the ledger sets `tolerance_multiplier \"0\"`. The selected 200/300-cent ledger passes under both the strict and default tolerance policies.",
        "",
        "**Balance-to-voucher mapping**",
        "",
        "| Assertion | Location | Expected | Actual | Required correction vouchers | Direct effects at cutoff |",
        "|---|---:|---:|---:|---|---|",
    ]

    for balance in mapping["balances"]:
        required = balance["required_correction_ids"] or ["—"]
        effects = []
        for effect in balance["correction_effects"]:
            sign = "+" if effect["delta_cents"] >= 0 else ""
            effects.append(f"{effect['id']} {sign}{effect['delta_cents']}c net subtree")
        for effect in balance["pad_effects"]:
            effects.append(f"{effect['id']} +{effect['delta_cents']}c Pad")
        effect_text = "<br>".join(effects) or "sealed opening history only"
        expected = f"{balance['expected_cents']}c"
        actual = f"{balance['actual_cents']}c"
        location = f"`{balance['source_location']}`"
        lines.append(
            f"| `{balance['assertion_id']}` | {location} | {expected} | {actual} | {', '.join(required)} | {effect_text} |"
        )

    lines.extend(
        [
            "",
            "**Retained Pad record**",
            "",
            f"- Source Pad: `{mapping['pad_record']['source_location']}` for `{mapping['pad_record']['account']}` from `{mapping['pad_record']['source_account']}` on `{mapping['pad_record']['date']}`.",
            f"- Signed Pad voucher metadata: `{mapping['pad_record']['voucher_id']}`, `{mapping['pad_record']['signed_amount_cents']} cents`.",
            f"- Native-loaded padding transaction: `{mapping['pad_record']['generated_location']}` with flag `P`, date `{mapping['pad_record']['generated_date']}`, amount `{mapping['pad_record']['generated_amount_text']}`.",
            "- The generated Pad entry has the same voucher metadata and exact A/source accounts; the selected corrections do not alter this 2024 Pad chain.",
            "",
            "**Order and counterfactuals**",
            "",
            "- Beancount sorts same-day `Balance` directives before transactions (`Balance` sort order `-1` versus transaction `0`), so `CV-02` on 2026-01-03 cannot repair the 2026-01-03 opening A assertion.",
            "- `CV-04` on 2026-01-05 is likewise after the same-day January 5 Balance check in native order and cannot replace `CV-03`.",
            "- A hypothetical outside-to-A injection on 2026-01-02 is outside `CV-01`'s B-to-A permission and raises the January 3 `Assets:Cash` parent to 12.00 CNY against the signed 10.00 CNY assertion.",
            "- Full enumeration and exact error locations are in `solution_report.json`; machine-readable mapping is in `balance_mapping.json`.",
            "",
        ]
    )
    MARKDOWN_PATH.write_text("\n".join(lines), encoding="utf-8")


def main():
    loader.initialize(use_cache=False)
    entries, load_errors, _ = loader.load_file(str(FINAL_PATH))
    if load_errors:
        raise SystemExit(f"Native loader returned errors: {load_errors!r}")

    check_returncode, check_payload = run_native_check()
    if check_returncode != 0 or check_payload.get("errors"):
        raise SystemExit(
            f"bean-check failed: rc={check_returncode}, payload={json.dumps(check_payload, ensure_ascii=False)}"
        )

    balance_results = replay_balances(entries)
    selected_ids = ["CV-01", "CV-03"]
    dependency_map = required_correction_ids(entries, balance_results, selected_ids)
    for balance in balance_results:
        balance["required_correction_ids"] = dependency_map.get(balance["assertion_id"], [])
        if not balance["passed_exact"]:
            raise SystemExit(f"Exact balance audit failed for {balance['assertion_id']}: {balance}")

    pad_entries = [entry for entry in entries if isinstance(entry, data.Pad)]
    padding_transactions = [
        entry
        for entry in entries
        if isinstance(entry, data.Transaction) and entry.flag == flags.FLAG_PADDING
    ]
    if len(pad_entries) != 1 or len(padding_transactions) != 1:
        raise SystemExit("Expected exactly one retained Pad and one generated padding transaction")

    pad = pad_entries[0]
    padding = padding_transactions[0]
    pad_a_posting = next(
        posting for posting in padding.postings if posting.account == pad.account
    )
    pad_source_posting = next(
        posting for posting in padding.postings if posting.account == pad.source_account
    )
    pad_record = {
        "source_location": f"{Path(pad.meta['filename']).name}:{pad.meta['lineno']}",
        "account": pad.account,
        "source_account": pad.source_account,
        "date": pad.date.isoformat(),
        "voucher_id": pad.meta.get("voucher_id"),
        "signed_amount_cents": int(pad.meta.get("signed_amount_cents")),
        "generated_location": f"{Path(padding.meta['filename']).name}:{padding.meta['lineno']}",
        "generated_date": padding.date.isoformat(),
        "generated_flag": padding.flag,
        "generated_narration": padding.narration,
        "generated_amount_text": str(pad_a_posting.units),
        "generated_debit_cents": cents_from_number(pad_a_posting.units.number),
        "generated_credit_cents": cents_from_number(pad_source_posting.units.number),
    }
    if pad_record["generated_debit_cents"] != 100 or pad_record["generated_credit_cents"] != -100:
        raise SystemExit(f"Pad supplement amount/account changed: {pad_record}")
    if pad_record["voucher_id"] != "PAD-59914-20240601-PADA-100":
        raise SystemExit("Pad source voucher identity changed")

    correction_transactions = [
        entry
        for entry in entries
        if isinstance(entry, data.Transaction) and entry.meta.get("correction_id")
    ]
    correction_records = [
        {
            "id": transaction.meta["correction_id"],
            "location": f"{Path(transaction.meta['filename']).name}:{transaction.meta['lineno']}",
            "date": transaction.date.isoformat(),
            "amount_cents": int(transaction.meta["amount_cents"]),
            "postings": [
                {"account": posting.account, "delta_cents": cents_from_number(posting.units.number)}
                for posting in transaction.postings
            ],
        }
        for transaction in sorted(correction_transactions, key=lambda item: item.meta["correction_id"])
    ]
    if [item["id"] for item in correction_records] != selected_ids:
        raise SystemExit(f"Unexpected correction transactions: {correction_records}")

    mapping = {
        "question_id": "GSB1109-PERSONAL-59914",
        "ledger": FINAL_PATH.name,
        "original_read_only_mode": oct(ORIGINAL_PATH.stat().st_mode & 0o777),
        "native_bean_check_exit": check_returncode,
        "native_errors": check_payload.get("errors", []),
        "selected_corrections": correction_records,
        "pad_record": pad_record,
        "balances": balance_results,
    }
    REPORT_PATH.write_text(json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    build_markdown(mapping, check_returncode, check_payload)

    print(json.dumps({
        "native_check": "passed",
        "balances_audited": len(balance_results),
        "selected": selected_ids,
        "pad_voucher": pad_record["voucher_id"],
        "mapping": REPORT_PATH.name,
        "markdown": MARKDOWN_PATH.name,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
