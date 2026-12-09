"""Tests for pygbif.harvest - manifest, resume, reopen and topic groups"""
import pytest

from pygbif.harvest import (
    COORDINATE_POLICY_NO_COORDINATES,
    HarvestInterrupted,
    HarvestManifest,
    ManifestError,
    harvest_topic,
)
from pygbif.harvest.model import digest


def page_records(prefix, page_index, page_size=2):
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
        for offset in range(page_size)
    ]


def fetcher_for(prefix, page_count, page_size=2):
    calls = []

    def fetch(page_index, **kwargs):
        calls.append(page_index)
        return {
            "records": page_records(prefix, page_index, page_size),
            "count": page_count * page_size,
            "offset": page_index * page_size,
            "endOfRecords": page_index == page_count - 1,
        }

    fetch.calls = calls
    return fetch


def new_manifest(tmp_path, topic_id="T", page_count=3, page_size=2,
                 revisions=("r1",), query=None, **kwargs):
    manifest = HarvestManifest.create(str(tmp_path / "harvest.json"))
    manifest.register_topic(
        {
            "topic_id": topic_id,
            "query": query or {"q": topic_id},
            "page_size": page_size,
            "page_count": page_count,
            "approved_revision_ids": list(revisions),
        },
        **kwargs
    )
    return manifest


def test_interrupted_run_resumes_only_missing_pages(tmp_path):
    manifest = new_manifest(tmp_path)
    fetch = fetcher_for("A", 3)
    with pytest.raises(HarvestInterrupted):
        harvest_topic(manifest, "T", "S", fetch, stop_after=1)
    assert fetch.calls == [0]
    plan = manifest.resume_plan("T", "S")
    assert plan["request_pages"] == [1, 2]
    assert plan["already_accepted_pages"] == [0]

    report = harvest_topic(manifest, "T", "S", fetch)
    assert fetch.calls == [0, 1, 2]
    assert report["pages_complete"] is True
    assert report["coverage_complete"] is True


def test_resume_does_not_duplicate_requests(tmp_path):
    manifest = new_manifest(tmp_path)
    fetch = fetcher_for("A", 3)
    harvest_topic(manifest, "T", "S", fetch)
    assert fetch.calls == [0, 1, 2]
    fetch.calls.clear()
    harvest_topic(manifest, "T", "S", fetch)
    assert fetch.calls == []
    requests = [entry["page_index"] for entry in manifest.request_log("T", "S")]
    assert sorted(requests) == [0, 1, 2]


def test_truncated_source_is_not_complete(tmp_path):
    manifest = new_manifest(tmp_path)
    fetch = fetcher_for("A", 3)
    with pytest.raises(HarvestInterrupted):
        harvest_topic(manifest, "T", "S", fetch, stop_after=2)
    assert manifest.assess("T")["complete"] is False
    assert manifest.topic("T")["status"] == "open"


def test_unrelated_topic_pages_are_untouched(tmp_path):
    manifest = new_manifest(tmp_path, topic_id="A")
    manifest.register_topic(
        {"topic_id": "B", "query": {"q": "B"}, "page_size": 2,
         "page_count": 3, "approved_revision_ids": ["r1"]}
    )
    fetch_a = fetcher_for("A", 3)
    fetch_b = fetcher_for("B", 3)
    with pytest.raises(HarvestInterrupted):
        harvest_topic(manifest, "A", "SA", fetch_a, stop_after=1)
    with pytest.raises(HarvestInterrupted):
        harvest_topic(manifest, "B", "SB", fetch_b, stop_after=1)

    harvest_topic(manifest, "A", "SA", fetch_a)
    assert fetch_b.calls == [0]
    assert [entry["page_index"] for entry in manifest.pages("B", "SB", ["r1"])] == [0]
    assert manifest.assess("B")["complete"] is False


def test_revision_bump_invalidates_old_pages(tmp_path):
    manifest = new_manifest(tmp_path)
    harvest_topic(manifest, "T", "S", fetcher_for("R1", 3))
    assert manifest.assess("T")["complete"] is True
    manifest.accept_revision("T", ["r2"])
    assert manifest.topic("T")["status"] == "open"
    assert manifest.assess("T")["complete"] is False
    assert manifest.resume_plan("T", "S")["request_pages"] == [0, 1, 2]

    harvest_topic(manifest, "T", "S", fetcher_for("R2", 3))
    assert manifest.assess("T")["complete"] is True
    assert len(manifest.pages("T", "S", ["r2"])) == 3


def test_reopen_requests_only_named_pages(tmp_path):
    manifest = new_manifest(tmp_path)
    fetch = fetcher_for("A", 3)
    harvest_topic(manifest, "T", "S", fetch)
    manifest.reopen("T", "edge mismatch")
    fetch.calls.clear()

    plan = manifest.reopened_pages("T", source_id="S", conflict_pages=[1])
    assert plan["pages"] == [1]
    report = harvest_topic(
        manifest, "T", "S", fetch, reopen=True, conflict_pages=[1]
    )
    assert fetch.calls == [1]
    assert report["pages_complete"] is True


def test_supplementary_signature_adds_pages(tmp_path):
    manifest = new_manifest(tmp_path)
    harvest_topic(manifest, "T", "S", fetcher_for("A", 3))
    manifest.record_supplementary_signature(
        topic_id="T", source_id="S", pages=[2], signature_id="CS-1"
    )
    plan = manifest.reopened_pages("T", source_id="S")
    assert plan["pages"] == [2]


def test_reopen_pages_do_not_cross_topic_boundary(tmp_path):
    manifest = new_manifest(tmp_path, topic_id="A")
    manifest.register_topic(
        {"topic_id": "B", "query": {"q": "B"}, "page_size": 2,
         "page_count": 3, "approved_revision_ids": ["r1"]}
    )
    harvest_topic(manifest, "A", "SA", fetcher_for("A", 3))
    with pytest.raises(ManifestError):
        manifest.reopened_pages("A", source_id="SA", conflict_pages=[3])


def test_tampered_supplementary_signature_is_rejected(tmp_path):
    manifest = new_manifest(tmp_path)
    harvest_topic(manifest, "T", "S", fetcher_for("A", 3))
    manifest.record_supplementary_signature(
        topic_id="T", source_id="S", pages=[1], signature_id="CS-1"
    )
    manifest.data["supplementary_signatures"][0]["pages"] = [0, 1, 2]
    with pytest.raises(ManifestError):
        manifest.supplementary_pages("T")


def test_page_rejection_keeps_manifest_resumable(tmp_path):
    manifest = new_manifest(tmp_path)

    def short_fetch(page_index, **kwargs):
        if page_index == 1:
            return {
                "records": page_records("A", 1)[:1],
                "count": 6,
                "offset": 2,
                "endOfRecords": False,
            }
        return fetcher_for("A", 3)(page_index, **kwargs)

    report = harvest_topic(manifest, "T", "S", short_fetch)
    assert report["pages_complete"] is False
    assert manifest.resume_plan("T", "S")["request_pages"] == [1]
    assert manifest.assess("T")["complete"] is False


def test_group_blocks_incompatible_revisions(tmp_path):
    manifest = new_manifest(
        tmp_path, topic_id="U", revisions=("r1",),
        topic_group_id="G", requires_common_revision=True
    )
    manifest.register_topic(
        {"topic_id": "V", "query": {"q": "V"}, "page_size": 2,
         "page_count": 3, "approved_revision_ids": ["r2"],
         "topic_group_id": "G", "requires_common_revision": True}
    )
    harvest_topic(manifest, "U", "SU", fetcher_for("U", 3))
    harvest_topic(manifest, "V", "SV", fetcher_for("V", 3))
    status = manifest.group_status("G")
    assert status["ready"] is False
    with pytest.raises(ManifestError):
        manifest.issue_group("G", product_id="G1")


def test_group_issues_when_compatible(tmp_path):
    manifest = new_manifest(
        tmp_path, topic_id="U", revisions=("r1",),
        topic_group_id="G", requires_common_revision=True
    )
    manifest.register_topic(
        {"topic_id": "V", "query": {"q": "V"}, "page_size": 2,
         "page_count": 3, "approved_revision_ids": ["r1"],
         "topic_group_id": "G", "requires_common_revision": True}
    )
    harvest_topic(manifest, "U", "SU", fetcher_for("U", 3))
    harvest_topic(manifest, "V", "SV", fetcher_for("V", 3))
    assert manifest.group_status("G")["ready"] is True
    result = manifest.issue_group("G", product_id="G1")
    assert len(result["products"]) == 2


def test_no_coordinate_topic_filters_but_keeps_coverage(tmp_path):
    manifest = new_manifest(
        tmp_path, coordinate_policy=COORDINATE_POLICY_NO_COORDINATES
    )
    records = [
        {"occurrenceID": "explicit", "hasCoordinate": False, "issues": [],
         "decimalLatitude": None, "decimalLongitude": None},
        {"occurrenceID": "omitted", "issues": []},
    ]

    def fetch(page_index, **kwargs):
        return {"records": records if page_index == 0 else page_records("A", page_index),
                "count": 6, "offset": page_index * 2,
                "endOfRecords": page_index == 2}

    harvest_topic(manifest, "T", "S", fetch)
    first = manifest.pages("T", "S", ["r1"])[0]
    assert first["record_count"] == 2
    assert first["kept_count"] == 1
    assert first["dropped_count"] == 1
    assert manifest.assess("T")["complete"] is True


def test_receipt_conflict_blocks_source(tmp_path):
    manifest = new_manifest(tmp_path, page_count=2, page_size=10)
    manifest.register_topic(
        {"topic_id": "T2", "query": {"q": "T2"}, "page_size": 10,
         "page_count": 2, "approved_revision_ids": ["r1"]}
    )
    manifest.make_page_receipt(
        topic_id="T2", source_id="S", revision_ids=["r1"],
        page_start=0, page_end=0, last_confirmed_page=0,
        first_edge={"row": 1, "page": 0, "position": 0, "occurrence_id": "a",
                    "content_fingerprint": "fa"},
        last_edge={"row": 10, "page": 0, "position": 9, "occurrence_id": "b",
                   "content_fingerprint": "fb"},
        page_digests={"0": digest(["x"])}, receipt_id="P0",
    )
    manifest.make_page_receipt(
        topic_id="T2", source_id="S", revision_ids=["r1"],
        page_start=0, page_end=1, last_confirmed_page=1,
        first_edge={"row": 1, "page": 0, "position": 0, "occurrence_id": "a",
                    "content_fingerprint": "fa"},
        last_edge={"row": 20, "page": 1, "position": 9, "occurrence_id": "c",
                   "content_fingerprint": "fc"},
        page_digests={"0": digest(["y"]), "1": digest(["z"])}, receipt_id="P1",
    )
    assert manifest.source_coverage("T2")["S"]["complete"] is False
    assert manifest.topic_candidates("T2") == []


def test_group_declared_revision_overrides_member_drift(tmp_path):
    manifest = new_manifest(tmp_path, topic_id="U", revisions=("r1",))
    manifest.register_topic(
        {"topic_id": "V", "query": {"q": "V"}, "page_size": 2,
         "page_count": 3, "approved_revision_ids": ["r1"]}
    )
    manifest.register_group(
        "G", approved_revision_ids=["r1"], members=["U", "V"],
        requires_common_revision=True,
    )
    harvest_topic(manifest, "U", "SU", fetcher_for("U", 3))
    harvest_topic(manifest, "V", "SV", fetcher_for("V", 3))
    # V drifts to r2 and completes there; the group still requires r1.
    manifest.accept_revision("V", ["r2"])
    harvest_topic(manifest, "V", "SV", fetcher_for("V2", 3))
    assert manifest.assess("V")["complete"] is True
    status = manifest.group_status("G")
    assert status["ready"] is False
    assert status["approved_revision_ids"] == ["r1"]
    with pytest.raises(ManifestError):
        manifest.issue_group("G", product_id="G1")


def test_same_occurrence_at_same_page_position_is_topic_scoped(tmp_path):
    shared = {"occurrenceID": "SHARED-1", "key": 1, "decimalLatitude": None,
              "decimalLongitude": None, "hasCoordinate": False, "issues": []}
    manifest = new_manifest(tmp_path, topic_id="A", page_count=2)
    manifest.register_topic(
        {"topic_id": "B", "query": {"q": "B"}, "page_size": 2,
         "page_count": 2, "approved_revision_ids": ["r1"]}
    )

    def fetch_a(page_index, **kwargs):
        data = [shared, {"occurrenceID": "A2", "key": 2, "hasCoordinate": False,
                         "decimalLatitude": None, "decimalLongitude": None,
                         "issues": []}]
        return {"records": data, "count": 4, "offset": page_index * 2,
                "endOfRecords": page_index == 1}

    def fetch_b(page_index, **kwargs):
        data = [shared, {"occurrenceID": "B2", "key": 3, "hasCoordinate": False,
                         "decimalLatitude": None, "decimalLongitude": None,
                         "issues": []}]
        return {"records": data, "count": 4, "offset": page_index * 2,
                "endOfRecords": page_index == 1}

    harvest_topic(manifest, "A", "SA", fetch_a)
    # B is truncated; A's complete evidence must not complete B.
    with pytest.raises(HarvestInterrupted):
        harvest_topic(manifest, "B", "SB", fetch_b, stop_after=1)
    assert manifest.assess("A")["complete"] is True
    assert manifest.assess("B")["complete"] is False
    assert manifest.accepted_page("A", "SA", ["r1"], 0)["first_edge"]["occurrence_id"] == "SHARED-1"
    assert manifest.resume_plan("B", "SB")["request_pages"] == [1]
    harvest_topic(manifest, "B", "SB", fetch_b)
    assert manifest.assess("B")["complete"] is True
    assert manifest.accepted_page("B", "SB", ["r1"], 0)["first_edge"]["occurrence_id"] == "SHARED-1"
