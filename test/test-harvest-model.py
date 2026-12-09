"""Tests for pygbif.harvest - record model and policies"""
import pytest

from pygbif.harvest.model import (
    COORDINATE_INVALID,
    COORDINATE_NOT_SUPPLIED,
    COORDINATE_POLICY_DEFAULT,
    COORDINATE_POLICY_NO_COORDINATES,
    COORDINATE_PRESENT,
    QUALITY_FAILED,
    QUALITY_OK,
    canonical_query,
    content_fingerprint,
    coordinate_proof,
    coordinate_state,
    normalise_record,
    page_count,
    query_digest,
    record_is_accepted,
)


def record(**kwargs):
    base = {"occurrenceID": "OID-1", "key": 1, "issues": []}
    base.update(kwargs)
    return base


def test_canonical_query_drops_paging_and_none():
    left = canonical_query({"taxonKey": "A", "country": None, "offset": 300, "limit": 10})
    right = canonical_query({"taxonKey": "A"})
    assert left == right
    assert query_digest({"taxonKey": "A"}) == query_digest({"taxonKey": "A", "limit": 5})


def test_canonical_query_normalises_booleans_and_sorts_lists():
    a = canonical_query({"hasCoordinate": True, "country": ["US", "GB"]})
    b = canonical_query({"country": ["GB", "US"], "hasCoordinate": "true"})
    assert a == b
    assert a["hasCoordinate"] == "true"


def test_page_count_and_zero_count():
    assert page_count(0, 300) == 0
    assert page_count(300, 300) == 1
    assert page_count(301, 300) == 2


def test_coordinate_states():
    assert coordinate_state(record(hasCoordinate=False)) == COORDINATE_NOT_SUPPLIED
    assert coordinate_state(record()) == COORDINATE_NOT_SUPPLIED
    assert coordinate_state(record(decimalLatitude=1.0)) == COORDINATE_INVALID
    assert coordinate_state(record(decimalLatitude=0, decimalLongitude=0)) == COORDINATE_INVALID
    assert coordinate_state(record(decimalLatitude=91.0, decimalLongitude=1.0)) == COORDINATE_INVALID
    assert coordinate_state(record(decimalLatitude=1.0, decimalLongitude=1.0)) == COORDINATE_PRESENT
    assert coordinate_state(record(issues=["COORDINATE_INVALID"])) == COORDINATE_INVALID


def test_coordinate_proof_requires_explicit_absence():
    assert coordinate_proof(record(hasCoordinate=False)) is True
    assert coordinate_proof(record(decimalLatitude=None, decimalLongitude=None)) is True
    assert coordinate_proof(record()) is False


def test_default_policy_keeps_unsupplied_and_quality_failures():
    unsupplied = normalise_record(record(hasCoordinate=False))
    failed = normalise_record(record(hasCoordinate=True, decimalLatitude=1.0,
                                     decimalLongitude=1.0, issues=["ZERO_COORDINATE"]))
    present = normalise_record(record(decimalLatitude=1.0, decimalLongitude=1.0))
    assert record_is_accepted(unsupplied, COORDINATE_POLICY_DEFAULT)
    assert record_is_accepted(failed, COORDINATE_POLICY_DEFAULT)
    assert not record_is_accepted(present, COORDINATE_POLICY_DEFAULT)


def test_no_coordinate_policy_requires_proof():
    explicit = normalise_record(record(hasCoordinate=False))
    omitted = normalise_record(record())
    failed = normalise_record(record(decimalLatitude=1.0, decimalLongitude=1.0,
                                     issues=["COORDINATE_INVALID"]))
    assert record_is_accepted(explicit, COORDINATE_POLICY_NO_COORDINATES)
    assert not record_is_accepted(omitted, COORDINATE_POLICY_NO_COORDINATES)
    assert not record_is_accepted(failed, COORDINATE_POLICY_NO_COORDINATES)


def test_quality_state():
    assert normalise_record(record())["quality_state"] == QUALITY_OK
    assert normalise_record(record(issues=["COORDINATE_OUT_OF_RANGE"]))["quality_state"] == QUALITY_FAILED


def test_content_fingerprint_ignores_crawl_noise():
    a = record(country="DE", lastInterpreted="2026-01-01")
    b = record(country="DE", lastInterpreted="2026-12-01", crawlId=999)
    assert content_fingerprint(a) == content_fingerprint(b)


def test_content_fingerprint_changes_with_content():
    assert content_fingerprint(record(country="DE")) != content_fingerprint(record(country="FR"))


def test_record_without_identity_is_rejected():
    with pytest.raises(ValueError):
        normalise_record({"issues": []})
