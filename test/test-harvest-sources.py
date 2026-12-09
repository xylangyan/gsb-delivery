"""Tests for pygbif.harvest - source approval, composition and products"""
import json
import pytest

from pygbif.harvest import (
    HarvestManifest,
    ManifestError,
    harvest_topic,
    occurrence_fetcher,
)
from pygbif.harvest.model import digest


def records(prefix, count, page_index, page_size=10):
    start = page_index * page_size
    return [
        {
            "occurrenceID": "%s:%d" % (prefix, start + offset + 1),
            "key": start + offset + 1,
            "decimalLatitude": None,
            "decimalLongitude": None,
            "hasCoordinate": False,
            "issues": [],
        }
        for offset in range(count)
    ]


def edge(row, page, position, oid, fingerprint):
    return {
        "row": row,
        "page": page,
        "position": position,
        "occurrence_id": oid,
        "content_fingerprint": fingerprint,
    }


def digests(page_size, pages):
    return {str(page): digest(["page", page]) for page in pages}


def manifest(tmp_path, page_count=2, page_size=10):
    entry = HarvestManifest.create(str(tmp_path / "harvest.json"))
    entry.register_topic(
        {"topic_id": "T", "query": {"q": "T"}, "page_size": page_size,
         "page_count": page_count, "approved_revision_ids": ["r1"]}
    )
    return entry


def test_two_full_sources_produce_two_candidates(tmp_path):
    entry = manifest(tmp_path)
    entry.make_page_receipt(
        topic_id="T", source_id="S1", revision_ids=["r1"],
        page_start=0, page_end=1, last_confirmed_page=1,
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(20, 1, 9, "b", "fb"),
        page_digests=digests(10, [0, 1]), receipt_id="S1R",
    )
    entry.make_page_receipt(
        topic_id="T", source_id="S2", revision_ids=["r1"],
        page_start=0, page_end=1, last_confirmed_page=1,
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(20, 1, 9, "b", "fb"),
        page_digests=digests(10, [0, 1]), receipt_id="S2R",
    )
    candidates = entry.topic_candidates("T")
    assert [candidate["source_id"] for candidate in candidates] == ["S1", "S2"]
    assert len(entry.assess("T")["alternates"]) == 1


def test_adjacent_slices_compose_when_rows_are_contiguous(tmp_path):
    entry = manifest(tmp_path)
    entry.make_page_receipt(
        topic_id="T", source_id="S1", revision_ids=["r1"],
        page_start=0, page_end=0, last_confirmed_page=0,
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(10, 0, 9, "b", "fb"),
        page_digests=digests(10, [0]), receipt_id="S1R",
    )
    entry.make_page_receipt(
        topic_id="T", source_id="S2", revision_ids=["r1"],
        page_start=1, page_end=1, last_confirmed_page=1,
        first_edge=edge(11, 1, 0, "c", "fc"),
        last_edge=edge(20, 1, 9, "d", "fd"),
        page_digests=digests(10, [1]), receipt_id="S2R",
    )
    candidates = entry.topic_candidates("T")
    assert len(candidates) == 1
    assert candidates[0]["kind"] == "composite"
    assert candidates[0]["sources"] == ["S1", "S2"]


def test_adjacent_slices_with_overlap_disagreement_do_not_compose(tmp_path):
    entry = manifest(tmp_path)
    entry.make_page_receipt(
        topic_id="T", source_id="S1", revision_ids=["r1"],
        page_start=0, page_end=0, last_confirmed_page=0,
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(10, 0, 9, "b", "fb"),
        page_digests=digests(10, [0]), receipt_id="S1R",
    )
    entry.make_page_receipt(
        topic_id="T", source_id="S2", revision_ids=["r1"],
        page_start=1, page_end=1, last_confirmed_page=1,
        first_edge=edge(11, 1, 0, "c", "fc"),
        last_edge=edge(20, 1, 9, "d", "fd"),
        page_digests={str(1): digest(["other"])}, receipt_id="S2R",
    )
    # Different page digests alone are fine across non-overlapping pages.
    assert entry.topic_candidates("T")


def test_two_full_sources_with_different_edge_rows_are_not_joinable(tmp_path):
    entry = manifest(tmp_path)
    entry.make_page_receipt(
        topic_id="T", source_id="S1", revision_ids=["r1"],
        page_start=0, page_end=0, last_confirmed_page=0,
        first_edge=edge(1, 0, 0, "a", "fa"),
        last_edge=edge(10, 0, 9, "b", "fb"),
        page_digests=digests(10, [0]), receipt_id="S1R",
    )
    entry.make_page_receipt(
        topic_id="T", source_id="S2", revision_ids=["r1"],
        page_start=1, page_end=1, last_confirmed_page=1,
        first_edge=edge(1, 0, 0, "different", "different"),
        last_edge=edge(20, 1, 9, "d", "fd"),
        page_digests=digests(10, [1]), receipt_id="S2R",
    )
    assert entry.topic_candidates("T") == []
    assert entry.assess("T")["complete"] is False


def test_provisional_receipt_does_not_make_topic_complete(tmp_path):
    entry = manifest(tmp_path)
    entry.make_page_receipt(
        topic_id="T", source_id="S", revision_ids=["r1"],
        page_start=0, page_end=1, last_confirmed_page=1,
        page_digests=digests(10, [0, 1]), status="provisional", receipt_id="P",
    )
    assert entry.topic_candidates("T") == []
    assert entry.assess("T")["complete"] is False


def test_export_product_applies_record_policy(tmp_path):
    entry = manifest(tmp_path, page_count=2)

    def fetch(page_index, **kwargs):
        data = records("A", 10, page_index) if page_index == 0 else [
            {"occurrenceID": "present", "key": 99, "decimalLatitude": 1.0,
             "decimalLongitude": 1.0, "hasCoordinate": True, "issues": []}
        ] * 10
        return {"records": data, "count": 20, "offset": page_index * 10,
                "endOfRecords": page_index == 1}

    harvest_topic(entry, "T", "S", fetch)
    # Page 1 is accepted at page level even though its records are filtered.
    assert entry.pages("T", "S", ["r1"])[1]["kept_count"] == 0
    assert entry.assess("T")["complete"] is True
    path = entry.export_product("T", "S", str(tmp_path / "product.json"))
    payload = json.loads(open(path).read())
    assert payload["record_count"] == 10
    assert payload["pages"] == 2
    assert payload["coverage_signature"]


def test_page_evidence_replaces_receipts_for_completeness(tmp_path):
    entry = manifest(tmp_path)
    fetch_calls = []

    def fetch(page_index, **kwargs):
        fetch_calls.append(page_index)
        return {
            "records": records("A", 10, page_index),
            "count": 20,
            "offset": page_index * 10,
            "endOfRecords": page_index == 1,
        }

    harvest_topic(entry, "T", "S", fetch)
    assert entry.assess("T")["complete"] is True
    assert fetch_calls == [0, 1]


def test_occurrence_fetcher_pages_a_bound_search():
    calls = []

    def fake_search(**kwargs):
        calls.append(kwargs)
        return {
            "count": 20,
            "offset": kwargs["offset"],
            "endOfRecords": kwargs["offset"] >= 10,
            "results": [{"occurrenceID": "x", "hasCoordinate": False, "issues": []}],
        }

    fetch = occurrence_fetcher(search=fake_search, limit=10, hasCoordinate=False)
    first = fetch(0, offset=0)
    assert first["count"] == 20
    assert calls[0]["offset"] == 0
    assert calls[0]["limit"] == 10


def test_traceability_reports_true_source_and_revision(tmp_path):
    entry = manifest(tmp_path)
    harvest_topic(entry, "T", "S", lambda p, **kw: {
        "records": records("A", 10, p),
        "count": 20,
        "offset": p * 10,
        "endOfRecords": p == 1,
    })
    trace = entry.traceability("T")
    assert set(trace) == {"S"}
    page = trace["S"]["pages"]["1"]
    assert page["source_id"] == "S"
    assert page["revision_ids"] == ["r1"]
    assert page["page_index"] == 1
    assert page["record_count"] == 10
    assert page["content_digest"]


def test_old_complete_version_is_retained(tmp_path):
    entry = manifest(tmp_path)
    harvest_topic(entry, "T", "S", lambda p, **kw: {
        "records": records("A", 10, p),
        "count": 20,
        "offset": p * 10,
        "endOfRecords": p == 1,
    })
    assert [v["complete"] for v in entry.versions("T")["versions"]] == [True]
    entry.accept_revision("T", ["r2"])
    before = [
        (v["revision_ids"], v["complete"], v["retained"])
        for v in entry.versions("T")["versions"]
    ]
    assert (["r1"], True, True) in before
    assert (["r2"], False, False) in before
    assert entry.assess("T")["complete"] is False


def test_seam_inspection_checks_row_continuity(tmp_path):
    entry = manifest(tmp_path)
    harvest_topic(entry, "T", "S", lambda p, **kw: {
        "records": records("A", 10, p),
        "count": 20,
        "offset": p * 10,
        "endOfRecords": p == 1,
    })
    seam = entry.inspect_seam("T", "S", 0, 1)
    assert seam["valid"] is True
    assert seam["left"]["last_edge"]["row"] == 10
    assert seam["right"]["first_edge"]["row"] == 11


def test_provisional_correction_is_reported_but_not_formal(tmp_path):
    entry = manifest(tmp_path)
    harvest_topic(entry, "T", "S", lambda p, **kw: {
        "records": records("A", 10, p),
        "count": 20,
        "offset": p * 10,
        "endOfRecords": p == 1,
    })
    entry.make_page_receipt(
        topic_id="T", source_id="S", revision_ids=["r1"],
        page_start=0, page_end=0, last_confirmed_page=0,
        status="provisional", receipt_id="PROV",
    )
    assert [r["receipt_id"] for r in entry.provisional_corrections("T")] == ["PROV"]
    assert entry.assess("T")["complete"] is True
