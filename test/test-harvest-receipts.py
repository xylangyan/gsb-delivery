"""Tests for pygbif.harvest - receipts and coverage algebra"""
import pytest

from pygbif.harvest.model import digest
from pygbif.harvest.receipts import (
    ReceiptError,
    coverage_gaps,
    coverage_signature,
    edge_conflicts,
    effective_range,
    make_receipt,
    seam_conflicts,
    verify_receipt,
)


def edge(row, page, position, oid, fingerprint):
    return {
        "row": row,
        "page": page,
        "position": position,
        "occurrence_id": oid,
        "content_fingerprint": fingerprint,
    }


def receipt(**kwargs):
    base = dict(
        receipt_id="R1",
        topic_id="T",
        source_id="S",
        revision_ids=["r1"],
        query_signature="q",
        page_start=0,
        page_end=2,
        last_confirmed_page=2,
        page_size=10,
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(30, 2, 9, "z", "fz"),
        page_digests={"0": "d0", "1": "d1", "2": "d2"},
    )
    base.update(kwargs)
    return make_receipt(**base)


def test_signature_is_stable_and_verifies():
    entry = receipt()
    assert verify_receipt(entry) == []
    assert entry["signature"] == receipt()["signature"]


def test_tampered_receipt_is_detected():
    entry = receipt()
    entry["page_end"] = 5
    problems = verify_receipt(entry)
    assert any("signature" in problem for problem in problems)


def test_last_confirmed_must_lie_in_range():
    with pytest.raises(ReceiptError):
        receipt(page_end=1, last_confirmed_page=2)


def test_truncated_receipt_effective_range():
    entry = receipt(page_start=0, page_end=5, last_confirmed_page=2)
    assert effective_range(entry) == (0, 2)


def test_coverage_gaps():
    assert coverage_gaps([(0, 1), (3, 4)], 5) == [(2, 2)]
    assert coverage_gaps([(0, 4)], 5) == []
    assert coverage_gaps([(1, 4)], 5) == [(0, 0)]
    assert coverage_gaps([(0, 3)], 5) == [(4, 4)]


def test_missing_confirmation_is_a_gap():
    entry = receipt(page_start=0, page_end=4, last_confirmed_page=2)
    assert coverage_gaps([effective_range(entry)], 5) == [(3, 4)]


def test_edge_conflicts_same_row():
    first = receipt(receipt_id="A")
    second = receipt(
        receipt_id="B",
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(30, 2, 9, "different", "different"),
    )
    conflicts = edge_conflicts([first, second])
    assert len(conflicts) == 1
    assert conflicts[0]["row"] == 30


def test_same_digest_edge_is_no_conflict():
    first = receipt(receipt_id="A")
    second = receipt(receipt_id="B")
    assert edge_conflicts([first, second]) == []


def test_page_digest_conflict_detected():
    first = receipt(receipt_id="A", page_digests={"0": "x"})
    second = receipt(receipt_id="B", page_digests={"0": "y"})
    conflicts = edge_conflicts([first, second])
    assert conflicts and conflicts[0]["kind"] == "page_digest_conflict"


def test_seam_requires_contiguous_rows():
    left = receipt(receipt_id="L", page_start=0, page_end=0, last_confirmed_page=0,
                   last_edge=edge(10, 0, 9, "b", "fb"),
                   page_digests={"0": "d0"})
    right = receipt(receipt_id="R", page_start=1, page_end=1, last_confirmed_page=1,
                    first_edge=edge(21, 1, 0, "c", "fc"),
                    last_edge=edge(30, 1, 9, "d", "fd"),
                    page_digests={"1": "d1"})
    problems = seam_conflicts(left, right)
    assert any(
        problem["kind"] in ("seam_disagreement", "coverage_gap")
        for problem in problems
    )


def test_seam_with_correct_rows_is_clean():
    left = receipt(receipt_id="L", page_start=0, page_end=0, last_confirmed_page=0,
                   last_edge=edge(10, 0, 9, "b", "fb"),
                   page_digests={"0": "d0"})
    right = receipt(receipt_id="R", page_start=1, page_end=1, last_confirmed_page=1,
                    first_edge=edge(11, 1, 0, "c", "fc"),
                    last_edge=edge(20, 1, 9, "d", "fd"),
                    page_digests={"1": "d1"})
    assert seam_conflicts(left, right) == []


def test_coverage_signature_changes_with_coverage():
    a = receipt(receipt_id="A", page_start=0, page_end=1, last_confirmed_page=1)
    b = receipt(receipt_id="B", page_start=1, page_end=2, last_confirmed_page=2)
    assert coverage_signature([a]) != coverage_signature([b])
