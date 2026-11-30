"""Tests for the versioned, mmap-backed prefix catalog.

The scenario mirrors a quote-approval dictionary:

* dict-v1 holds ``P``, ``PA`` and ``PA7`` (detail ``PA72`` must match the
  longest prefix ``PA7``);
* dict-v2 drops ``PA7`` and adds ``PB``; the rebuild also moves the surviving
  prefixes' internal ids;
* dict-v3 pauses the whole ``PA`` range while keeping ``P`` active.
"""

import json
import threading

import pytest

from marisa_catalog import (
    AuditService,
    VersionedPrefixCatalog,
    REASON_MATCH,
    REASON_NO_PREFIX,
    REASON_RANGE_PAUSED,
)

V1_ENTRIES = [("P", 1001), ("PA", 2002), ("PA7", 7007)]
V2_ENTRIES = [("P", 1001), ("P0", 9009), ("PA", 2002), ("PB", 8008)]
V3_ENTRIES = [("P", 1001), ("PA", 2002), ("PB", 8008)]


@pytest.fixture
def catalog(tmp_path):
    return VersionedPrefixCatalog(tmp_path / "dict")


@pytest.fixture
def published(catalog):
    catalog.publish("dict-v1", V1_ENTRIES)
    catalog.publish("dict-v2", V2_ENTRIES)
    catalog.publish("dict-v3", V3_ENTRIES, paused=["PA"])
    return catalog


def test_v1_longest_prefix_wins(published):
    result = published.resolve("PA72", version="dict-v1")

    assert result.version == "dict-v1"
    assert result.prefix == "PA7"
    assert result.candidates == ("P", "PA", "PA7")
    assert result.matched is True
    assert result.reason == REASON_MATCH
    assert result.business_no == 7007
    # The internal dictionary number is persisted together with the prefix.
    assert result.internal_id == published.open_window("dict-v1").internal_id("PA7")


def test_every_result_exposes_version_prefix_and_reason(published):
    for detail, expected_reason in [
        ("PA72", REASON_MATCH),
        ("ZZZ", REASON_NO_PREFIX),
    ]:
        result = published.resolve(detail, version="dict-v1").to_dict()
        assert {"version", "prefix", "reason", "internal_id", "business_no"} <= result.keys()
        assert result["version"] == "dict-v1"
        assert result["reason"] == expected_reason


def test_rebuild_reassigns_internal_ids_but_keeps_business_number(published):
    v1 = published.open_window("dict-v1")
    v2 = published.open_window("dict-v2")

    # Inserting "P0" before "PA" shifts the surviving prefix's internal id.
    assert v1.internal_id("PA") != v2.internal_id("PA")
    # The caller-owned business number is stable across the rebuild.
    assert v1.resolve("PA").business_no == v2.resolve("PA").business_no == 2002


def test_stored_internal_id_alone_is_ambiguous_after_rebuild(published):
    """Documents the original bug: an id read through the new trie is wrong."""
    import marisa_trie

    v1_trie = marisa_trie.Trie(["P", "PA", "PA7"], order=marisa_trie.LABEL_ORDER)
    v2_trie = marisa_trie.Trie(["P", "P0", "PA", "PB"], order=marisa_trie.LABEL_ORDER)

    stale_id = v1_trie.key_id("PA7")
    assert v1_trie.restore_key(stale_id) == "PA7"
    # The same numeric id means a different category in the rebuilt dictionary.
    assert v2_trie.restore_key(stale_id) != "PA7"


def test_new_order_uses_new_dictionary_old_order_kept(published):
    # Current version is the last published one.
    assert published.current_version == "dict-v3"

    # A batch that opened the v1 window before later publishes keeps v1.
    old_window = published.open_window("dict-v1")
    assert old_window.version == "dict-v1"
    assert old_window.resolve("PA72").prefix == "PA7"

    # New reads (no explicit version) follow the newest effective rules.
    new_result = published.resolve("PA72", version="dict-v2")
    assert new_result.version == "dict-v2"
    assert new_result.prefix == "PA"
    assert new_result.candidates == ("P", "PA")
    assert new_result.business_no == 2002

    # The pinned old window is unaffected by the later publishes.
    assert old_window.resolve("PA72").prefix == "PA7"
    old_window.close()


def test_explicit_version_selection_re_audits_old_approval(published, tmp_path):
    audit = AuditService(published, tmp_path / "audit.jsonl")
    entry = audit.record_approval("PA72", version="dict-v1", approval_id="A-1")

    assert entry["version"] == "dict-v1"
    assert entry["prefix"] == "PA7"
    assert entry["internal_id"] == 2
    assert entry["business_no"] == 7007

    # Re-audit always routes through the version recorded on the approval.
    reviewed = audit.review("A-1")
    assert reviewed.version == "dict-v1"
    assert reviewed.prefix == "PA7"
    assert reviewed.business_no == 7007
    assert reviewed.reason == REASON_MATCH

    # Even though the current dictionary no longer contains PA7.
    assert "PA7" not in published.open_window("dict-v2").trie


def test_paused_range_blocks_without_falling_through_to_base_rule(published):
    result = published.resolve("PA72", version="dict-v3")

    assert result.matched is False
    assert result.reason == REASON_RANGE_PAUSED
    assert result.prefix == "PA"
    assert result.candidates == ("P", "PA")
    # "P" is still active but must not be used as a bottom-level fallback.
    assert result.business_no == 2002

    # A detail that only matches the still-active "P" is allowed through.
    p_only = published.resolve("P999", version="dict-v3")
    assert p_only.prefix == "P"
    assert p_only.reason == REASON_MATCH


def test_unknown_detail_reports_miss_reason(published):
    result = published.resolve("ZZZ", version="dict-v1")
    assert result.matched is False
    assert result.reason == REASON_NO_PREFIX
    assert result.prefix is None
    assert result.internal_id is None
    assert result.candidates == ()


def test_versions_are_persisted_as_mmap_files(published, tmp_path):
    store = tmp_path / "dict"
    files = {p.name for p in store.iterdir()}
    assert {"dict-v1.marisa", "dict-v2.marisa", "dict-v3.marisa"} <= files
    assert {"dict-v1.json", "dict-v2.json", "dict-v3.json", "catalog.json"} <= files

    # A brand-new catalog over the same directory re-maps the old dictionaries.
    reopened = VersionedPrefixCatalog(store)
    assert reopened.current_version == "dict-v3"
    assert set(reopened.versions()) == {"dict-v1", "dict-v2", "dict-v3"}
    assert reopened.resolve("PA72", version="dict-v1").prefix == "PA7"


def test_audit_survives_catalog_reopen(published, tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    AuditService(published, audit_path).record_approval(
        "PA72", version="dict-v1", approval_id="OLD"
    )

    fresh_catalog = VersionedPrefixCatalog(tmp_path / "dict")
    reviewed = AuditService(fresh_catalog, audit_path).review("OLD")
    assert reviewed.version == "dict-v1"
    assert reviewed.prefix == "PA7"
    assert reviewed.business_no == 7007


def test_window_is_pinned_and_refcounted(published):
    assert published.open_window_count("dict-v1") == 0
    window = published.open_window("dict-v1")
    assert published.open_window_count("dict-v1") == 1

    with published.open_window("dict-v1") as nested:
        assert published.open_window_count("dict-v1") == 2
        assert nested.resolve("PA72").prefix == "PA7"
    assert published.open_window_count("dict-v1") == 1

    window.close()
    assert published.open_window_count("dict-v1") == 0
    with pytest.raises(RuntimeError):
        window.resolve("PA72")


def test_publish_keeps_inflight_readers_on_their_own_mapping(catalog):
    catalog.publish("dict-v1", V1_ENTRIES)
    old_window = catalog.open_window("dict-v1")

    errors = []

    def reader():
        try:
            for _ in range(200):
                result = old_window.resolve("PA72")
                assert result.prefix == "PA7"
                assert result.business_no == 7007
        except AssertionError as exc:  # pragma: no cover - failure path
            errors.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    catalog.publish("dict-v2", V2_ENTRIES)
    catalog.publish("dict-v3", V3_ENTRIES, paused=["PA"])
    thread.join()

    assert not errors
    assert old_window.resolve("PA72").prefix == "PA7"
    assert catalog.resolve("PA72").reason == REASON_RANGE_PAUSED
    old_window.close()


def test_duplicate_version_and_prefix_are_rejected(catalog):
    catalog.publish("dict-v1", V1_ENTRIES)
    with pytest.raises(ValueError):
        catalog.publish("dict-v1", V1_ENTRIES)
    with pytest.raises(ValueError):
        catalog.publish("other", [("P", 1), ("P", 2)])


def test_paused_prefix_must_exist(catalog):
    with pytest.raises(ValueError):
        catalog.publish("dict-bad", V1_ENTRIES, paused=["NOPE"])


def test_unknown_version_raises(catalog):
    catalog.publish("dict-v1", V1_ENTRIES)
    with pytest.raises(KeyError):
        catalog.open_window("does-not-exist")
    with pytest.raises(KeyError):
        catalog.resolve("PA72", version="does-not-exist")


def test_invalid_version_id_rejected(catalog):
    with pytest.raises(ValueError):
        catalog.publish("../escape", V1_ENTRIES)


def test_sidecar_records_paused_and_business_numbers(published, tmp_path):
    sidecar = json.loads((tmp_path / "dict" / "dict-v3.json").read_text())
    assert sidecar["paused"] == ["PA"]
    assert sidecar["business_numbers"]["PA"] == 2002
