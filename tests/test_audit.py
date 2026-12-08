"""Tests for the position-preserving exact-decimal audit subsystem.

The scenarios mirror the finance old-ledger handoff: precise decimals losing
scale on the JSON fast path, trailing zeros lost after quote repair, string
remarks that look like amounts, truncated number words without a precise basis,
and duplicate keys with different effective reader choices.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from json_repair.audit import (
    audit_file,
    audit_text,
    classify_number_word,
    exact_loads,
    main as audit_main,
    query_ledger,
    render_exact,
)
from json_repair.json_repair import cli as repair_cli

WORKSPACE = Path(__file__).resolve().parents[1]

NARRATIVE_JSONL = "\n".join(
    [
        '{"id": "R001", "memo": "期初备注 123.40 元", "amount": 50.00}',
        '{"id": "R002", "amount": 1.2300, "big": 12345678901234567890.123456789, "negzero": -0.00}',
        '{"id": "R003", "amount": 100.00"}',
        '{"id": "R004", "amount": 123.4',
        '{"id": "R005", "amount": 123.}',
        '{"id": "R006", "amount": 1.2e}',
        '{"id": "R007", "amount": 1.00, "amount": 2.00}',
        '{"id": "R008", "amount": "1.00", "amount": 2.00}',
        '{"id": "R009", "amount": 1,234.56}',
        '{"id": "R010", "memo": "remark code R001 and X001y", "amount": 9.90}',
    ]
) + "\n"

NARRATIVE_DOCUMENT = """\
{
  "volume": "old-ledger-2026-11",
  "entries": [
    {"id": "R001", "memo": "期初备注 123.40 元", "amount": 50.00},
    {"id": "R002", "amount": 1.2300, "negzero": -0.00},
    {"id": "R003", "amount": 100.00"},
    {"id": "R005", "amount": 123.},
    {"id": "R007", "amount": 1.00, "amount": 2.00}
  ]
}
"""


def _literals(report: dict, literal: str, context: str | None = None) -> list[dict]:
    return [
        occ
        for occ in report["occurrences"]
        if occ["literal"] == literal and (context is None or occ["context"] == context)
    ]


def _byte_slice(source: str, occurrence: dict) -> str:
    raw = source.encode("utf-8")
    position = occurrence["position"]
    return raw[position["byte_start"] : position["byte_end"]].decode("utf-8")


# ---------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("literal", "value", "scale", "trailing_zeros", "zero_sign"),
    [
        ("1.2300", "1.2300", 4, 2, None),
        ("100.00", "100.00", 2, 2, None),
        ("-0.00", "-0.00", 2, 2, "negative"),
        ("0.00", "0.00", 2, 2, "positive"),
        ("42", "42", 0, 0, None),
        ("1e3", "1E+3", 0, 0, None),
        ("1,234.56", "1234.56", 2, 0, None),
        ("+1.20", "1.20", 2, 1, None),
    ],
)
def test_classify_complete_words_keep_all_attributes(
    literal: str, value: str, scale: int, trailing_zeros: int, zero_sign: str | None
) -> None:
    info = classify_number_word(literal)
    assert info.confirmable is True
    assert info.status == "confirmed"
    assert info.value == value
    assert info.scale == scale
    assert info.trailing_zeros == trailing_zeros
    assert info.zero_sign == zero_sign
    assert info.reason is None


@pytest.mark.parametrize(
    ("literal", "reason"),
    [
        ("123.", "dangling_decimal_point"),
        ("1.2e", "dangling_exponent"),
        ("1e", "dangling_exponent"),
        ("-", "empty_number_word"),
        ("00", "non_canonical_leading_zero"),
        ("123abc", "malformed_number_word"),
    ],
)
def test_classify_broken_words_have_no_precise_basis(literal: str, reason: str) -> None:
    info = classify_number_word(literal)
    assert info.confirmable is False
    assert info.value is None
    assert info.scale is None
    assert info.zero_sign is None
    assert info.reason == reason


# ---------------------------------------------------------------- JSONL audit


def test_audit_jsonl_mode_and_exact_precision() -> None:
    report = audit_text(NARRATIVE_JSONL, source="old_ledger.jsonl")
    assert report["source"]["mode"] == "jsonl"

    scaled = _literals(report, "1.2300", "structural")
    assert len(scaled) == 1
    occ = scaled[0]
    assert occ["value"] == "1.2300"
    assert occ["scale"] == 4
    assert occ["decimal_exponent"] == -4
    assert occ["trailing_zeros"] == 2
    assert occ["zero_sign"] is None
    assert _byte_slice(NARRATIVE_JSONL, occ) == "1.2300"

    big = _literals(report, "12345678901234567890.123456789", "structural")
    assert len(big) == 1
    assert big[0]["value"] == "12345678901234567890.123456789"
    assert big[0]["scale"] == 9
    assert _byte_slice(NARRATIVE_JSONL, big[0]) == "12345678901234567890.123456789"

    neg_zero = _literals(report, "-0.00", "structural")
    assert len(neg_zero) == 1
    assert neg_zero[0]["zero_sign"] == "negative"
    assert neg_zero[0]["value"] == "-0.00"
    assert _byte_slice(NARRATIVE_JSONL, neg_zero[0]) == "-0.00"


def test_remark_string_and_corrupt_amount_are_distinguishable() -> None:
    report = audit_text(NARRATIVE_JSONL)
    remark = _literals(report, "123.40", "string_content")
    amount = _literals(report, "50.00", "structural")
    assert len(remark) == 1
    assert len(amount) == 1
    assert remark[0]["as_amount_entry"] is False
    assert remark[0]["entry_kind"] == "string_text"
    assert remark[0]["key"] == "memo"
    assert amount[0]["as_amount_entry"] is True
    assert remark[0]["position"]["byte_start"] != amount[0]["position"]["byte_start"]
    assert _byte_slice(NARRATIVE_JSONL, remark[0]) == "123.40"

    # Digit runs embedded in alphanumeric codes are not standalone number words.
    assert _literals(report, "001", "string_content") == []


def test_truncated_words_are_explicitly_unconfirmable() -> None:
    report = audit_text(NARRATIVE_JSONL)
    for literal, reason in [("123.", "dangling_decimal_point"), ("1.2e", "dangling_exponent")]:
        hits = _literals(report, literal, "structural")
        assert len(hits) == 1
        assert hits[0]["confirmable"] is False
        assert hits[0]["basis"] == "none"
        assert hits[0]["value"] is None
        assert hits[0]["reason"] == reason

    # ``123.4`` is a complete word even though its record line is cut; the
    # number itself still has a precise basis.
    complete = _literals(report, "123.4", "structural")
    assert len(complete) == 1 and complete[0]["status"] == "confirmed"

    assert report["conclusions"]["unconfirmable_words_have_no_precise_basis"] == 2
    anomaly_literals = {item["literal"] for item in report["anomalies"]}
    assert {"123.", "1.2e"} <= anomaly_literals


def test_repaired_jsonl_is_legal_and_keeps_original_words() -> None:
    report = audit_text(NARRATIVE_JSONL)
    repaired_lines = [line for line in report["repaired_text"].splitlines() if line.strip()]
    assert len(repaired_lines) == 10
    repaired_records = [json.loads(line) for line in repaired_lines]
    assert len(repaired_records) == 10

    repaired_text = report["repaired_text"]
    # The exact words that float round-tripping would erase must survive.
    assert "1.2300" in repaired_text
    assert "-0.00" in repaired_text
    assert '"amount":100.00' in repaired_text or '"amount": 100.00' in repaired_text
    assert '"amount": 1.00, "amount": 2.00' in repaired_text

    route = report["route_consistency"]
    assert route["malformed_units_repaired"] == 5
    assert route["repaired_units_valid_json"] == 5


def test_duplicate_keys_expose_both_readers_and_sources() -> None:
    report = audit_text(NARRATIVE_JSONL, checks=["amount"])
    groups = [g for g in report["duplicate_groups"] if g["line"] == 7]
    assert len(groups) == 1
    group = groups[0]
    assert group["member_count"] == 2
    assert [member["literal"] for member in group["members"]] == ["1.00", "2.00"]
    normal = group["normal_reader"]
    assert normal["engine"].startswith("json.loads")
    assert normal["effective_member_index"] == 1
    assert normal["value"] == 2.0
    assert normal["source_position"]["line"] == 7
    assert normal["source_position"]["byte_start"] == group["members"][1]["position"]["byte_start"]
    assert group["precise_entry"]["values"] == ["1.00", "2.00"]
    assert len(group["precise_entry"]["sources"]) == 2
    assert group["entry_choice_diverges"] is True
    assert group["value_diverges"] is True

    # String-first duplicate: the normal reader still selects the numeric last.
    string_group = [g for g in report["duplicate_groups"] if g["line"] == 8]
    assert len(string_group) == 1
    assert string_group[0]["normal_reader"]["value"] == 2.0
    assert any(member.get("value_kind") == "string" and member.get("text") == "1.00"
               for member in string_group[0]["members"])

    field_check = next(c for c in report["checks"] if c["selector"] == "amount")
    assert field_check["match_count"] == 12
    # The broad field selector also reaches the two truncated amount words.
    assert field_check["verdict"] == "unconfirmable_basis"
    target = next(match for match in field_check["matches"] if match["literal"] == "2.00" and match["path"] == "$.amount" and match["position"]["line"] == 7)
    assert target["readings"]["normal"]["value"] == 2.0
    assert target["readings"]["normal"]["float_matches_exact_word"] is True

    r007_check = audit_text(NARRATIVE_JSONL, checks=["id=R007"])
    r007_result = r007_check["checks"][0]
    assert r007_result["verdict"] == "confirmed"
    assert r007_result["match_count"] == 2


@pytest.mark.parametrize(
    "selector",
    ["$.amount", "amount", "id=R002", "#3"],
)
def test_selector_kinds(selector: str) -> None:
    report = audit_text(NARRATIVE_JSONL, checks=[selector])
    assert report["checks"], selector
    result = report["checks"][0]
    assert result["match_count"] >= 1, selector
    if selector == "id=R002":
        literals = {match["literal"] for match in result["matches"]}
        assert {"1.2300", "-0.00"} <= literals
    if selector == "#3":
        assert result["matches"][0]["ordinal"] == 3


def test_offset_and_position_selectors_use_original_location() -> None:
    report = audit_text(NARRATIVE_JSONL)
    target = next(occ for occ in report["occurrences"] if occ["literal"] == "100.00")
    position = target["position"]

    by_offset = audit_text(NARRATIVE_JSONL, checks=[f"at={position['byte_start'] + 1}"])
    offset_result = by_offset["checks"][0]
    assert offset_result["match_count"] == 1
    assert offset_result["matches"][0]["id"] == target["id"]

    by_position = audit_text(NARRATIVE_JSONL, checks=[f"{position['line']}:{position['column']}"])
    position_result = by_position["checks"][0]
    assert position_result["match_count"] == 1
    assert position_result["matches"][0]["id"] == target["id"]


def test_route_consistency_on_fixture() -> None:
    report = audit_text(NARRATIVE_JSONL)
    assert report["conclusions"]["precise_literal_match_rate"] == 1.0
    assert report["conclusions"]["route_consistency_rate"] == 1.0
    route = report["route_consistency"]
    assert route["malformed_units_repaired"] == 5
    assert route["repaired_units_valid_json"] == 5


# ---------------------------------------------------------------- document mode


def test_document_mode_emits_one_valid_readable_json(tmp_path: Path) -> None:
    source = tmp_path / "old_volume.json"
    source.write_text(NARRATIVE_DOCUMENT, encoding="utf-8")
    report = audit_file(source, checks=["$.entries[1].amount", "id=R007"])

    assert report["source"]["mode"] == "document"
    repaired_path = tmp_path / "old_volume.json.repaired.json"
    assert repaired_path.exists()
    repaired = json.loads(repaired_path.read_text(encoding="utf-8"))
    assert repaired["volume"] == "old-ledger-2026-11"
    assert repaired["entries"][1]["amount"] == 1.23
    repaired_text = repaired_path.read_text(encoding="utf-8")
    assert "1.2300" in repaired_text
    assert "-0.00" in repaired_text
    assert "100.00" in repaired_text

    amount = next(o for o in report["occurrences"] if o["literal"] == "1.2300")
    assert amount["path"] == "$.entries[1].amount"
    assert amount["position"]["line"] == 5

    dup = next(g for g in report["duplicate_groups"] if g["path"] == "$.entries[4].amount")
    assert dup["normal_reader"]["value"] == 2.0
    assert [m["literal"] for m in dup["members"]] == ["1.00", "2.00"]

    check_paths = {c["selector"]: c for c in report["checks"]}
    path_check = check_paths["$.entries[1].amount"]
    assert path_check["match_count"] == 1
    assert path_check["matches"][0]["value"] == "1.2300"
    id_check = check_paths["id=R007"]
    assert id_check["match_count"] == 2


def test_audit_file_jsonl_artifacts_and_ledger_query(tmp_path: Path) -> None:
    source = tmp_path / "ledger.jsonl"
    source.write_text(NARRATIVE_JSONL, encoding="utf-8")
    report = audit_file(source, checks=["id=R007"], verify_all=True)

    report_path = tmp_path / "ledger.jsonl.audit.json"
    ledger_path = tmp_path / "ledger.jsonl.reconcile.jsonl"
    repaired_path = tmp_path / "ledger.jsonl.repaired.jsonl"
    assert report_path.exists() and ledger_path.exists() and repaired_path.exists()

    written_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert written_report["schema"] == "json_repair.audit/v1"
    assert written_report["source"]["mode"] == "jsonl"

    ledger_records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert len(ledger_records) == report["stats"]["occurrences_total"]
    assert all("position" in record and "literal" in record for record in ledger_records)

    repaired_records = [json.loads(line) for line in repaired_path.read_text(encoding="utf-8").splitlines()]
    assert len(repaired_records) == 10

    queried = list(query_ledger(ledger_path, field="amount", path="$.amount"))
    assert queried
    by_id = list(query_ledger(ledger_path, occurrence_id=ledger_records[0]["id"]))
    assert len(by_id) == 1
    offset = ledger_records[0]["position"]["byte_start"] + 1
    at_offset = list(query_ledger(ledger_path, at_offset=offset))
    assert any(record["id"] == ledger_records[0]["id"] for record in at_offset)


def test_issues_ledger_mode_only_keeps_relevant_records(tmp_path: Path) -> None:
    source = tmp_path / "ledger.jsonl"
    source.write_text(NARRATIVE_JSONL, encoding="utf-8")
    report = audit_file(source, checks=["id=R005"], ledger_mode="issues")
    ledger_path = Path(report["outputs"]["ledger"])
    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    literals = {record["literal"] for record in records}
    # Truncated words plus the R005 checked scope are retained.
    assert "123." in literals and "1.2e" in literals
    assert "50.00" not in literals


# ---------------------------------------------------------------- exact entry


def test_exact_loads_preserves_duplicate_pairs_and_literals() -> None:
    tree = exact_loads('{"amount": 1.00, "amount": 2.00, "zero": -0.00}')
    rendered = render_exact(tree, indent=None)
    assert rendered == '{"amount":1.00,"amount":2.00,"zero":-0.00}'
    reparsed = json.loads(rendered)
    assert reparsed == {"amount": 2.0, "zero": -0.0}


# ---------------------------------------------------------------- CLI


def test_audit_cli_main_and_repair_cli_dispatch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "ledger.jsonl"
    source.write_text(NARRATIVE_JSONL, encoding="utf-8")
    result = audit_main([str(source), "--check", "amount", "--quiet"])
    assert result == 0
    assert (tmp_path / "ledger.jsonl.audit.json").exists()
    assert (tmp_path / "ledger.jsonl.reconcile.jsonl").exists()
    assert (tmp_path / "ledger.jsonl.repaired.jsonl").exists()

    capsys.readouterr()
    result = repair_cli(["audit", str(source), "--check", "id=R002", "--quiet"])
    assert result == 0


def test_audit_cli_query_subcommand(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "ledger.jsonl"
    source.write_text(NARRATIVE_JSONL, encoding="utf-8")
    audit_main([str(source), "--quiet"])
    ledger = tmp_path / "ledger.jsonl.reconcile.jsonl"
    result = audit_main(["query", str(ledger), "--field", "amount", "--ordinal", "3"])
    assert result == 0
    output = capsys.readouterr().out
    record = json.loads(output.strip().splitlines()[0])
    assert record["ordinal"] == 3


def test_audit_cli_document_summary_without_quiet(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "old_volume.json"
    source.write_text(NARRATIVE_DOCUMENT, encoding="utf-8")
    result = audit_main([str(source), "--check", "id=R007"])
    assert result == 0
    output = capsys.readouterr().out
    assert "mode=document" in output
    assert "repaired document: valid_json=True" in output


# ---------------------------------------------------------------- scale


def test_large_jsonl_streaming_keeps_bounded_outputs(tmp_path: Path) -> None:
    line_count = 20_000
    target_line = 12_345
    lines = []
    for index in range(line_count):
        if index == target_line:
            # Raw line keeps the exact decimal word (json.dumps would float-normalize it).
            lines.append('{"id": "TARGET-12345", "amount": 8888.8800, "memo": "hit 123.40"}')
        else:
            amount = f"{(index % 900) + 1}.{(index % 100):02d}"
            lines.append(f'{{"id": "R{index:06d}", "amount": {amount}, "ok": true}}')
    source = tmp_path / "big.jsonl"
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    report = audit_file(source, checks=["id=TARGET-12345"], ledger_mode="issues")
    assert report["source"]["nonempty_lines"] == line_count
    assert report["performance"]["lines_per_second"] is not None
    target_check = next(c for c in report["checks"] if c["selector"] == "id=TARGET-12345")
    assert target_check["match_count"] == 1
    assert target_check["matches"][0]["literal"] == "8888.8800"
    assert target_check["matches"][0]["value"] == "8888.8800"

    ledger_path = Path(report["outputs"]["ledger"])
    ledger_lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert ledger_lines  # issues ledger is non-empty (target + maybe anomalies)
    for line in ledger_lines:
        json.loads(line)

    repaired_path = Path(report["outputs"]["repaired"])
    repaired_count = sum(1 for line in repaired_path.read_text(encoding="utf-8").splitlines() if line.strip())
    assert repaired_count == line_count


def test_cli_module_runs_as_subprocess(tmp_path: Path) -> None:
    source = tmp_path / "ledger.jsonl"
    source.write_text(NARRATIVE_JSONL[:200], encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(WORKSPACE / "src")}
    completed = subprocess.run(
        [sys.executable, "-m", "json_repair.audit", str(source), "--quiet"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=WORKSPACE,
    )
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "ledger.jsonl.audit.json").exists()
