# -*- coding: utf-8 -*-
"""Behavioral tests for the edition-relation receipt audit.

Run with the pinned venv (the repo setup.cfg adds a --cov flag that needs
pytest-cov in the full dev environment):

    .venv/bin/python -m pytest tests/test_edition_audit.py -o addopts="" -q
"""

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from edition_audit import Ledger, assess_pair, run_order_task, normalize_isbn
from edition_audit.cli import main as cli_main
from edition_audit.selftest import run_self_checks

ROOT = Path(__file__).resolve().parent.parent
LEDGER_DIR = ROOT / "ledger"

A = "9780826497529"
A10 = "0826497527"
B = "9780132350884"
B10 = "0132350882"
C = "9780201616224"
C10 = "020161622X"

D = "9780321888884"
E = "9780134685991"
F = "9780596517748"
M = "9787121363450"
N = "9780012345672"


@pytest.fixture(scope="module")
def sample():
    return Ledger.load(str(LEDGER_DIR / "sample.json"))


@pytest.fixture(scope="module")
def formal():
    return Ledger.load(str(LEDGER_DIR / "formal.json"))


# ---------------------------------------------------------------------------
# ISBN normalization via isbnlib
# ---------------------------------------------------------------------------

class TestNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            (A, A),
            (A10, A),
            ("978-0-8264-9752-9", A),
            (B10, B),
            (C10, C),
            (" 0826497527 ", A),
        ],
    )
    def test_isbn10_merges_into_isbn13(self, raw, expected):
        assert normalize_isbn(raw) == expected

    @pytest.mark.parametrize("raw", ["12345", "not-an-isbn", "9780826497520", "0826497520", ""])
    def test_invalid_isbn_rejected(self, raw):
        assert normalize_isbn(raw) is None

    def test_uses_isbnlib_validator(self):
        import isbnlib._core as core

        assert core.EAN13(A10) == A
        assert normalize_isbn(A10) == core.EAN13(A10)
        assert normalize_isbn(A10) == A


# ---------------------------------------------------------------------------
# Small sample timeline
# ---------------------------------------------------------------------------

class TestSampleTimeline:
    def test_initial_ab_dual_source_with_duplicate_isbn10_evidence(self, sample):
        assessment = assess_pair(sample, A, B, state="original")
        assert assessment.approved
        assert assessment.witness_sources == ["blue", "red"]
        red = assessment.source_paths["red"]
        assert set(red.receipt_ids) == {"R-RED-A-AB-001", "R-RED-A-AB-I10-002"}
        # The ISBN-10 export is attributed to the same red source, not a new one.
        assert sample.canonical_source(
            sample.receipt_by_id("R-RED-A-AB-I10-002")
        ) == "red"
        assert len(sample.sources) == 3

    def test_initial_bc_blue_green_red_empty(self, sample):
        assessment = assess_pair(sample, B, C, state="original")
        assert assessment.approved
        assert assessment.witness_sources == ["blue", "green"]
        assert "red" not in assessment.source_paths

    def test_initial_ac_blue_chain_only_but_display_connected(self, sample):
        assessment = assess_pair(sample, A, C, state="original")
        assert not assessment.approved
        assert assessment.status == "single_source"
        assert assessment.witness_sources == ["blue"]
        blue_chain = assessment.source_paths["blue"]
        assert blue_chain.nodes == [A, B, C]
        assert assessment.display_connected is True

    def test_missing_slot_distinct_from_empty_receipt(self, sample):
        missing = sample.missing_slots()
        assert len(missing) == 1
        assert missing[0].slot_id == "E-GREEN-A-001"
        empty_ids = {r.receipt_id for r in sample.empty_receipts()}
        assert "R-RED-B-EMPTY-003" in empty_ids
        effective_original = {r.receipt_id for r in sample.effective_receipts("original")}
        assert "R-RED-B-EMPTY-003" in effective_original  # empty receipt still exists

    def test_red_correction_grants_ac_approval(self, sample):
        assessment = assess_pair(sample, A, C, state="K-RED-B-ADD-C-001")
        assert assessment.approved
        assert assessment.witness_sources == ["blue", "red"]
        red_chain = assessment.source_paths["red"]
        assert {"R-RED-A-AB-001", "R-RED-B-BC-ERR-007"} <= set(red_chain.receipt_ids)
        # The superseded empty receipt no longer contributes (it never had edges).
        superseded = sample.supersession_map(
            sample.orders_for_state("K-RED-B-ADD-C-001")
        )
        assert superseded["R-RED-B-EMPTY-003"] == "K-RED-B-ADD-C-001"

    def test_blue_revocation_withdraws_ac_but_display_stays(self, sample):
        final_ac = assess_pair(sample, A, C, state="current")
        assert not final_ac.approved
        assert final_ac.witness_sources == ["red"]
        assert final_ac.display_connected is True
        assert final_ac.status == "single_source"

        final_ab = assess_pair(sample, A, B, state="current")
        assert not final_ab.approved
        assert final_ab.witness_sources == ["red"]

        final_bc = assess_pair(sample, B, C, state="current")
        assert final_bc.approved
        assert final_bc.witness_sources == ["blue", "green", "red"]
        blue_bc = final_bc.source_paths["blue"]
        assert "R-BLUE-B-BC-005" in blue_bc.receipt_ids
        assert "R-BLUE-A-AB-004" not in blue_bc.receipt_ids

    def test_history_records_grant_then_withdraw_basis(self, sample):
        from edition_audit.approve import assess_pair_checkpoints

        history = assess_pair_checkpoints(sample, A, C)
        by_cp = {h["checkpoint"]: h for h in history}
        assert by_cp["original"]["witness_sources"] == ["blue"]
        assert by_cp["K-RED-B-ADD-C-001"]["change_from_previous"] == "approval_granted"
        revoke = by_cp["K-BLUE-REVOKE-AB-002"]
        assert revoke["change_from_previous"] == "approval_withdrawn"
        assert revoke["witness_sources"] == ["red"]

    def test_query_accepts_isbn10_endpoint_notation(self, sample):
        via10 = assess_pair(sample, A10, C10, state="current")
        via13 = assess_pair(sample, A, C, state="current")
        assert via10.a == A and via10.b == C
        assert via10.witness_sources == via13.witness_sources == ["red"]


# ---------------------------------------------------------------------------
# Formal catalog batch task
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def report(formal):
    return run_order_task(formal, "BATCH-AUTH-20261204-01")


class TestFormalBatchTask:
    def test_scope_is_incremental(self, report):
        assert set(report.recomputed_sources) == {"jia", "yi"}
        assert report.skipped_pair_ids == ["W-MN"]
        assert set(report.rechecked_pair_ids) == {"W-DE", "W-DF"}
        assert "ding" in report.reused_sources
        assert report.scope["superseded_receipt_ids"] == [
            "R-JIA-DE-MARC-1001",
            "R-JIA-DF-CSV-2009",
            "R-YI-DF-JSON-4010",
        ]

    def test_wde_marc_removal_kept_alive_by_same_source_csv(self, report):
        diff = next(d for d in report.pair_diffs if d.pair.pair_id == "W-DE")
        assert diff.before.approved and diff.after.approved
        assert diff.change_kind == "witnesses_changed"
        jia_after = diff.after.source_paths["jia"]
        assert set(jia_after.receipt_ids) == {"R-JIA-DE-CSV-2002"}
        assert diff.after.witness_sources == ["jia", "yi"]

    def test_wdf_redundant_then_merged_disconnect(self, report):
        diff = next(d for d in report.pair_diffs if d.pair.pair_id == "W-DF")
        assert diff.before.approved
        assert diff.before.witness_sources == ["jia", "yi"]
        assert not diff.after.approved
        assert diff.after.witness_sources == []
        assert not diff.after.display_connected
        assert diff.change_kind == "approval_withdrawn"

    def test_single_receipt_removal_probes_keep_route(self, report):
        probes = {
            (p.superseded_receipt_id, p.pair_id): p for p in report.probes
        }
        p_jia = probes[("R-JIA-DF-CSV-2009", "W-DF")]
        p_yi = probes[("R-YI-DF-JSON-4010", "W-DF")]
        assert p_jia.route_remains and p_jia.remaining_sources == ["yi"]
        assert p_yi.route_remains and p_yi.remaining_sources == ["jia"]
        # The MARC removal probe for W-DE also survives via the CSV twin.
        p_marc = probes[("R-JIA-DE-MARC-1001", "W-DE")]
        assert p_marc.route_remains

    def test_wmn_out_of_scope_reused(self, report):
        diff = next(d for d in report.pair_diffs if d.pair.pair_id == "W-MN")
        assert not diff.recomputed
        assert not diff.changed
        assert diff.before.status == "single_source"

    def test_atomic_and_immutable(self, formal, report):
        assert report.atomic is True
        assert report.persisted_status_updates == []
        snapshot = {
            r.receipt_id: (r.signed, tuple(r.returned_isbns))
            for r in formal.base_receipts
        }
        run_order_task(formal, "BATCH-AUTH-20261204-01")
        again = {
            r.receipt_id: (r.signed, tuple(r.returned_isbns))
            for r in formal.base_receipts
        }
        assert snapshot == again

    def test_task_json_serializable(self, formal, report):
        payload = report.to_dict(formal)
        text = json.dumps(payload, ensure_ascii=False)
        assert "BATCH-AUTH-20261204-01" in text
        assert "approval_withdrawn" in text


# ---------------------------------------------------------------------------
# CLI contract
# ---------------------------------------------------------------------------

class TestCLI:
    def test_selftest_command_passes(self):
        rc = cli_main(["selftest", "--format", "json"])
        # cli_main prints JSON; capture via subprocess for exit code sanity.
        assert rc == 0

    def test_pair_json_output(self, capsys):
        rc = cli_main(
            ["pair", A, C, "--ledger", str(LEDGER_DIR / "sample.json"), "--format", "json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["approved"] is False
        assert [w["source_id"] for w in payload["witness_sources"]] == ["red"]
        assert payload["witness_sources"][0]["source_name"] == "红目录"
        assert payload["display_merge"]["connected"] is True

    def test_pair_original_state_json(self, capsys):
        rc = cli_main(
            ["pair", A, C, "--ledger", "sample", "--state", "original", "--format", "json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["approved"] is False
        assert [w["source_id"] for w in payload["witness_sources"]] == ["blue"]

    def test_task_cli_json(self, capsys):
        rc = cli_main(
            ["task", "--batch", "BATCH-AUTH-20261204-01", "--ledger", "formal", "--format", "json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        kinds = {r["pair_id"]: r["change_kind"] for r in payload["pair_results"]}
        assert kinds["W-DF"] == "approval_withdrawn"
        assert kinds["W-DE"] == "witnesses_changed"
        assert kinds["W-MN"] == "unchanged_out_of_scope"

    def test_recheck_cli_sample_order(self, capsys):
        rc = cli_main(
            ["recheck", "--order", "K-RED-B-ADD-C-001", "--ledger", "sample", "--format", "json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        kinds = {r["pair_id"]: r["change_kind"] for r in payload["pair_results"]}
        assert kinds["W-AC"] == "approval_granted"

    def test_roster_text_and_markdown(self, capsys):
        assert cli_main(["roster", "--ledger", "sample"]) == 0
        out = capsys.readouterr().out
        assert "本地清册" in out and "R-RED-A-AB-I10-002" in out
        assert cli_main(["roster", "--ledger", "formal", "--format", "markdown"]) == 0
        md = capsys.readouterr().out
        assert "SIGNOFF-JIA-01" in md and "R-JIA-DF-CSV-2009-REV1" in md

    def test_unknown_ledger_exits_2(self, capsys):
        assert cli_main(["pair", A, B, "--ledger", "does-not-exist"]) == 2

    def test_module_entrypoint_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-m", "edition_audit", "selftest"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        assert "19/19 checks passed" in proc.stdout


# ---------------------------------------------------------------------------
# Delivered artifacts and untouched isbnlib entry
# ---------------------------------------------------------------------------

class TestArtifactsAndUpstreamEntry:
    def test_ledger_files_exist_and_parse(self):
        for name in ("sample.json", "formal.json"):
            data = json.loads((LEDGER_DIR / name).read_text(encoding="utf-8"))
            assert data["receipts"]
            assert data["orders"]
            assert data["watchlist"]

    def test_selftest_all_green(self):
        results = run_self_checks()
        failures = [r for r in results if not r.ok]
        assert not failures, [f"{r.name}: {r.detail}" for r in failures]

    def test_ordinary_isbnlib_editions_entry_still_validates(self):
        import isbnlib
        from isbnlib._exceptions import NotValidISBNError

        assert callable(isbnlib.editions)
        with pytest.raises(NotValidISBNError):
            isbnlib.editions("not-an-isbn")

    def test_pair_cli_human_contains_key_evidence(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["pair", A, C, "--ledger", "sample", "--history"])
        assert rc == 0
        text = buf.getvalue()
        assert "核准结论: 未核准" in text
        assert "K-BLUE-REVOKE-AB-002" in text
        assert "approval_withdrawn" in text


# ---------------------------------------------------------------------------
# Symmetry, notation and model edge cases
# ---------------------------------------------------------------------------

class TestSymmetryAndEdgeCases:
    def test_relation_is_undirected(self, sample):
        fwd = assess_pair(sample, A, C, state="current")
        rev = assess_pair(sample, C, A, state="current")
        assert fwd.witness_sources == rev.witness_sources == ["red"]
        assert fwd.approved is rev.approved is False
        assert rev.source_paths["red"].nodes == list(
            reversed(fwd.source_paths["red"].nodes)
        )

    def test_mixed_isbn10_isbn13_notation(self, sample):
        mixed = assess_pair(sample, A10, C, state="K-RED-B-ADD-C-001")
        assert mixed.a == A and mixed.b == C
        assert mixed.approved
        assert mixed.witness_sources == ["blue", "red"]

    def test_same_book_is_not_a_pair(self, sample):
        result = assess_pair(sample, A10, A, state="current")
        assert result.same_book is True
        assert result.status == "same_book"
        assert result.approved is False
        payload = result.to_dict(sample)
        assert payload["query"]["same_book"] is True

    def test_in_memory_rules_unsigned_self_equivalence_and_bad_tokens(self):
        data = {
            "ledger_id": "unit",
            "approval_threshold": 2,
            "books": {},
            "sources": [
                {"source_id": "s1", "name": "甲"},
                {"source_id": "s2", "name": "乙"},
            ],
            "attributions": [],
            "receipts": [
                {
                    "receipt_id": "r1", "source_id": "s1",
                    "queried_isbn": A, "returned_isbns": [B, "9999999999999"],
                    "signed": True,
                },
                {
                    "receipt_id": "r2", "source_id": "s2",
                    "queried_isbn": A10, "returned_isbns": [B10],
                    "signed": True,
                },
                {
                    "receipt_id": "r3", "source_id": "s1",
                    "queried_isbn": A, "returned_isbns": [B],
                    "signed": False,
                },
                {
                    "receipt_id": "r4", "source_id": "s1",
                    "queried_isbn": A, "returned_isbns": [A10],
                    "signed": True,
                },
            ],
            "orders": [],
            "watchlist": [],
        }
        ledger = Ledger.load_dict(data)
        assessment = assess_pair(ledger, A, B)
        assert assessment.approved
        assert assessment.witness_sources == ["s1", "s2"]
        s1_receipts = set(assessment.source_paths["s1"].receipt_ids)
        assert s1_receipts == {"r1"}  # unsigned r3 excluded; self-equivalent r4 no edge
        payload = assessment.to_dict(ledger)
        bad = [u for u in payload["unresolved_isbn_tokens"] if u["raw"] == "9999999999999"]
        assert bad and bad[0]["receipt_id"] == "r1"

    def test_history_json_contains_full_old_chains(self, capsys):
        rc = cli_main(
            ["pair", A, C, "--ledger", "sample", "--history", "--format", "json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        revoke_cp = next(
            h for h in payload["checkpoint_history"]
            if h["checkpoint"] == "K-BLUE-REVOKE-AB-002"
        )
        full = revoke_cp["full_assessment"]
        assert full["status"] == "single_source"
        assert [w["source_id"] for w in full["witness_sources"]] == ["red"]
        granted_cp = next(
            h for h in payload["checkpoint_history"]
            if h["checkpoint"] == "K-RED-B-ADD-C-001"
        )
        assert granted_cp["full_assessment"]["approved"] is True
        blue_chain = next(
            w for w in granted_cp["full_assessment"]["witness_sources"]
            if w["source_id"] == "blue"
        )
        assert "R-BLUE-A-AB-004" in blue_chain["path"]["receipt_ids"]
