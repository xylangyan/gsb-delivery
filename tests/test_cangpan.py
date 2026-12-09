"""Contract tests for the Cangpan (仓盘) provenance system.

These tests encode every behaviour in the task narrative:

* dotted string paths traverse nested keys while single-segment list paths
  name literal keys, and the two query styles stay distinct sources;
* public references bind to stable object identities and survive moves;
* positional paths evaluate at the current version's slot occupant;
* cross-table moves require dual signatures on one batch number and keep
  the old public/official version until the second signature arrives;
* status distinguishes returned / in-transit / formal;
* reports reopen against the catalog version captured at creation;
* sparse overlays keep large catalogs cheap;
* interleaved key styles, moves, revocations and deletions stay accurate.
"""

from __future__ import annotations

import tracemalloc

import pytest

import cangpan as cp
from cangpan import (
    CangpanSystem,
    MoveState,
    PathRef,
    ReferenceState,
    VersionedCatalog,
    parse_path,
    read,
)


# ---------------------------------------------------------------------------
# 1. The two path key styles
# ---------------------------------------------------------------------------


LITERAL_NESTED_DOC = {"a.b": 5, "a": {"b": 3}}


def test_dotted_string_reads_nested_value():
    assert read(LITERAL_NESTED_DOC, "a.b") == 3


def test_single_segment_list_reads_literal_key():
    assert read(LITERAL_NESTED_DOC, ["a.b"]) == 5


def test_explicit_segments_reads_nested_value():
    assert read(LITERAL_NESTED_DOC, ["a", "b"]) == 3


def test_path_refs_keep_distinct_source_identity():
    dotted = parse_path("a.b")
    literal = parse_path(["a.b"])
    assert isinstance(dotted, PathRef) and isinstance(literal, PathRef)
    assert dotted.style == "dotted"
    assert literal.style == "list"
    assert dotted.segments == ("a", "b")
    assert literal.segments == ("a.b",)
    assert dotted.source_key != literal.source_key
    assert dotted.text == literal.text == "a.b"
    assert literal.is_literal_key is True
    assert dotted.is_literal_key is False


def test_path_read_matches_pydash_semantics():
    import pydash as _

    documents = [
        {"a.b": 5, "a": {"b": 3}},
        {"a": {"b": [0, {"c": 7}]}},
        [10, 20, {"x": 1}],
        {"k": {"dotted.key": "lit", "nested": {"v": 9}}},
    ]
    routes = ["a.b", ["a.b"], "a.b.1.c", ["a", "b", 1, "c"], 2, ["2", "x"], "k.dotted.key", ["k", "dotted.key"]]
    for document in documents:
        for route in routes:
            if isinstance(route, str) and route == "2":
                continue
            expected = _.get(document, route)
            actual = read(document, route, default="__MISSING__")
            if expected is None:
                assert actual in (None, "__MISSING__")
            else:
                assert actual == expected


def test_missing_path_default_and_raise():
    assert read({"a": 1}, "b.c", default=None) is None
    with pytest.raises(KeyError):
        read({"a": 1}, "b.c")


# ---------------------------------------------------------------------------
# 2. The signed register never merges the two verified queries
# ---------------------------------------------------------------------------


def test_sign_register_keeps_two_verified_sources_separate():
    system = CangpanSystem(tables={"inventory": LITERAL_NESTED_DOC})
    first = system.read("a.b", table="inventory", verified=True, verifier="clerk-1")
    second = system.read(["a.b"], table="inventory", verified=True, verifier="clerk-2")
    assert first == 3 and second == 5

    ledger = system.signbook
    dotted_entry = ledger.source_of("a.b")
    literal_entry = ledger.source_of(["a.b"])
    assert dotted_entry is not None and literal_entry is not None
    assert dotted_entry.source_key == ("dotted", ("a", "b"))
    assert literal_entry.source_key == ("list", ("a.b",))
    assert dotted_entry is not literal_entry
    assert ledger.source_count == 2
    assert dotted_entry.verified and literal_entry.verified
    assert [record.value for record in ledger.records] == [3, 5]


def test_verify_source_is_style_specific():
    ledger = cp.SourceLedger()
    ledger.record_query("a.b", value=3)
    ledger.record_query(["a.b"], value=5)
    ledger.verify_source("a.b", verifier="auditor")
    assert ledger.source_of("a.b").verified is True
    assert ledger.source_of(["a.b"]).verified is False


# ---------------------------------------------------------------------------
# 3. Stable identity references survive moves; positional reads follow version
# ---------------------------------------------------------------------------


def _build_ab_world():
    system = CangpanSystem(
        tables={
            "source": {"list": [{"id": "A", "name": "同名物", "qty": 10}]},
            "target": {"page": {"items": {}}},
        }
    )
    system.adopt_object("A", "source", ["list", 0], name="同名物")
    ref_page_1 = system.publish_reference("page-one", "A", reference_id="REF-A-1")
    ref_page_2 = system.publish_reference("page-two", "A", reference_id="REF-A-2")
    return system, ref_page_1, ref_page_2


def test_two_pages_publish_references_to_same_identity():
    system, ref1, ref2 = _build_ab_world()
    assert ref1.page == "page-one" and ref2.page == "page-two"
    refs = system.references.for_object("A")
    assert [ref.reference_id for ref in refs] == ["REF-A-1", "REF-A-2"]
    assert all(ref.object_id == "A" for ref in refs)


def test_reference_follows_identity_after_approved_move():
    system, ref1, _ = _build_ab_world()
    system.move(
        "A",
        "source",
        "target",
        "BATCH-A",
        source_path=["list", 0],
        target_path=["page", "items", "A"],
    )
    resolution = system.resolve_reference("REF-A-1")
    assert resolution.valid is True
    assert resolution.object.object_id == "A"
    assert resolution.location == {"table": "target", "path": ["page", "items", "A"], "style": "list", "text": "page.items.A"}
    assert system.resolve_public_reference("REF-A-1").location.table == "target"
    # The reference's current public value is A at the new position.
    assert system.references.resolve_value("REF-A-1")["id"] == "A"


def test_old_position_reads_new_occupant_b_after_swap():
    system, _, _ = _build_ab_world()
    system.move(
        "A",
        "source",
        "target",
        "BATCH-A",
        source_path=["list", 0],
        target_path=["page", "items", "A"],
    )
    # B, a same-named object, is placed at A's old slot.
    system.register_object(
        "B",
        name="同名物",
        table="source",
        path=["list", 0],
        data={"qty": 99},
    )
    occupant = system.read(["list", 0], table="source")
    assert occupant["id"] == "B"
    assert occupant["name"] == "同名物"
    assert occupant["qty"] == 99

    # Identity-bound references still point at A, never at B.
    assert system.resolve_reference("REF-A-1").object.object_id == "A"
    assert system.resolve_reference("REF-A-2").object.object_id == "A"
    assert system.official_provenance("A")[-1]["event_type"] == "move_committed"
    assert system.official_provenance("B")[0]["event_type"] == "object_registered"


def test_reference_invalid_only_on_deletion_or_revocation():
    system, ref1, ref2 = _build_ab_world()
    system.move(
        "A",
        "source",
        "target",
        "BATCH-A",
        source_path=["list", 0],
        target_path=["page", "items", "A"],
    )
    # Moving alone does not invalidate.
    assert system.reference_is_valid("REF-A-1")
    assert system.reference_is_valid("REF-A-2")

    system.revoke_reference("REF-A-1")
    assert system.reference_is_valid("REF-A-1") is False
    assert system.resolve_reference("REF-A-1").reason == "reference_revoked"
    # The other reference survives revocation of the first.
    assert system.reference_is_valid("REF-A-2") is True

    system.approve_delete("A")
    assert system.get_object("A").state == "deleted"
    assert system.reference_is_valid("REF-A-2") is False
    assert system.resolve_reference("REF-A-2").reason == "object_deleted"
    assert system.references.get("REF-A-2").status == ReferenceState.INVALID.value


def test_deletion_requires_approval():
    system, _, _ = _build_ab_world()
    with pytest.raises(PermissionError):
        system.delete_object("A", approved=False)
    assert system.get_object("A").is_active


# ---------------------------------------------------------------------------
# 4. Dual-signature cross-table moves and status states
# ---------------------------------------------------------------------------


def test_dual_signature_requires_same_batch_and_actual_tables():
    system, _, _ = _build_ab_world()
    system.request_move(
        "A", "source", "target", "BATCH-7",
        source_path=["list", 0], target_path=["page", "items", "A"],
    )
    # A signature from a table that is not party to the batch is rejected.
    system.catalog.add_table("other", {})
    with pytest.raises(cp.SignatureError):
        system.sign_move("BATCH-7", table="other")
    # The source table cannot sign as the target role.
    with pytest.raises(cp.SignatureError):
        system.sign_move("BATCH-7", role="target", table="source")
    # Each role signs once.
    system.sign_move("BATCH-7", role="source")
    with pytest.raises(cp.SignatureError):
        system.sign_move("BATCH-7", role="source")


def test_in_transit_keeps_old_public_and_official_version():
    system, _, _ = _build_ab_world()
    order = system.request_move(
        "A", "source", "target", "BATCH-9",
        source_path=["list", 0], target_path=["page", "items", "A"],
    )
    assert system.move_status("BATCH-9") == MoveState.IN_TRANSIT.value
    system.sign_move("BATCH-9", role="source", signer="source-clerk")
    assert order.signature_count == 1
    assert system.move_status("BATCH-9") == "in_transit"
    assert system.public_version == 0
    assert system.catalog.version == 0
    # Public read table still shows A at the source position.
    assert system.public_read("source", ["list", 0])["id"] == "A"
    assert system.public_read("target", ["page", "items", "A"], default=None) is None
    # Official provenance has no committed move yet.
    assert not any(e["event_type"] == "move_committed" for e in system.official_provenance("A"))

    system.sign_move("BATCH-9", role="target", signer="target-clerk")
    assert system.move_status("BATCH-9") == "formal"
    assert system.get_move("BATCH-9").committed_version == 1
    assert system.public_version == 1
    assert system.public_read("target", ["page", "items", "A"])["id"] == "A"
    assert system.catalog.read("source", ["list", 0], default=None) is None
    assert any(e["event_type"] == "move_committed" for e in system.official_provenance("A"))


def test_returned_move_changes_nothing():
    system, _, _ = _build_ab_world()
    system.request_move(
        "A", "source", "target", "BATCH-R",
        source_path=["list", 0], target_path=["page", "items", "A"],
    )
    system.sign_move("BATCH-R", role="source")
    system.sign_move("BATCH-R", role="target", decision="returned", note="目标表退回")
    assert system.move_status("BATCH-R") == "returned"
    order = system.get_move("BATCH-R")
    assert order.rejection["role"] == "target"
    assert system.get_object("A").location.table == "source"
    assert system.public_read("source", ["list", 0])["id"] == "A"
    assert system.catalog.version == 0
    with pytest.raises(cp.InvalidMoveTransition):
        system.sign_move("BATCH-R", role="source")


def test_status_query_distinguishes_all_three_states():
    system, _, _ = _build_ab_world()
    system.request_move("A", "source", "target", "B1", source_path=["list", 0])
    assert system.move_status("B1") == "in_transit"

    system.request_move("A", "source", "target", "B2", source_path=["list", 0])
    system.sign_move("B2", role="source")
    system.sign_move("B2", role="target", decision="rejected")
    assert system.move_status("B2") == "returned"

    system.move("A", "source", "target", "B3", source_path=["list", 0],
                target_path=["page", "items", "A"])
    assert system.move_status("B3") == "formal"
    assert {system.move_status(b) for b in ("B1", "B2", "B3")} == {
        "in_transit", "returned", "formal"
    }


def test_chinese_role_and_decision_aliases():
    system, _, _ = _build_ab_world()
    system.request_move("A", "source", "target", "BATCH-CN",
                        source_path=["list", 0], target_path=["page", "items", "A"])
    system.sign_move("BATCH-CN", role="源表")
    system.sign_move("BATCH-CN", role="目标表", decision="同意")
    assert system.move_status("BATCH-CN") == "formal"


# ---------------------------------------------------------------------------
# 5. Old reports reopen against the catalog as of their time
# ---------------------------------------------------------------------------


def test_report_reopens_with_historical_catalog():
    system, _, _ = _build_ab_world()
    system.move(
        "A", "source", "target", "BATCH-A",
        source_path=["list", 0], target_path=["page", "items", "A"],
    )
    system.register_object("B", name="同名物", table="source", path=["list", 0],
                           data={"qty": 7})
    report = system.create_report(
        "2026-11 old report",
        queries=[("source", ["list", 0], "旧位置")],
    )
    assert report.version == system.catalog.version == 2
    assert report.entries[0].object_id == "B"

    # Later another change happens at the old position.
    system.register_object("C", name="又一个", table="source", path=["list", 0],
                           data={"qty": 1})
    assert system.read(["list", 0], table="source")["id"] == "C"

    reopened = system.reopen_report(report.report_id)
    assert reopened.version == 2
    assert reopened.read("source", ["list", 0])["id"] == "B"
    assert reopened.report.entries[0].value["qty"] == 7
    # Current head has moved on to C.
    assert system.read(["list", 0], table="source")["id"] == "C"


def test_report_captures_two_key_styles_as_separate_lines():
    system = CangpanSystem(tables={"inventory": LITERAL_NESTED_DOC})
    report = system.create_report(
        "path audit",
        queries=[
            ("inventory", "a.b", "dotted route"),
            ("inventory", ["a.b"], "literal key route"),
        ],
    )
    values = [entry.value for entry in report.entries]
    assert values == [3, 5]
    assert [entry.style for entry in report.entries] == ["dotted", "list"]


# ---------------------------------------------------------------------------
# 6. Scale: hundreds of thousands of unrelated paths, few mutations
# ---------------------------------------------------------------------------


def test_large_catalog_sparse_mutations_are_fast_and_bounded():
    path_count = 300_000
    huge = {f"path-{index:06d}": {"index": index, "payload": f"v{index}"} for index in range(path_count)}
    system = CangpanSystem(tables={"big": huge})

    tracemalloc.start()
    before_current, before_peak = tracemalloc.get_traced_memory()

    # Reads across the huge base are O(depth).
    assert system.public_read("big", ["path-000000"])["index"] == 0
    assert system.public_read("big", ["path-299999"])["index"] == path_count - 1
    assert read(huge, "path-123456.payload") == "v123456"

    # Change a handful of objects via sparse overlays.
    system.register_object("MOVE-A", table="big", path=["path-000001"], data={"changed": True})
    system.catalog.set_path("big", ["path-000002", "nested", "leaf"], 42)
    system.catalog.delete_path("big", ["path-000003"])

    after_current, after_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # Affected slots reflect changes; unrelated hundreds of thousands stay intact.
    assert system.public_read("big", ["path-000001"])["id"] == "MOVE-A"
    assert system.public_read("big", ["path-000002", "nested", "leaf"]) == 42
    assert system.public_read("big", ["path-000003"], default=None) is None
    assert system.public_read("big", ["path-299999"])["index"] == path_count - 1
    assert read(huge, "path-299999.payload") == f"v{path_count - 1}"

    # Only the affected slots live in overlays.
    changed = system.catalog.changed_paths()
    assert len(changed) == 3
    # Peak incremental traced memory from the mutation window stays well below
    # the size of a full copy of the catalog (a conservative bound).
    peak_growth = after_peak - before_peak
    assert peak_growth < 20 * 1024 * 1024, peak_growth


def test_historical_views_do_not_copy_base():
    catalog = VersionedCatalog({"big": {f"k{i}": i for i in range(100_000)}})
    catalog.set_path("big", ["k1"], -1)
    catalog.set_path("big", ["k2"], -2)
    view = catalog.view(1)
    assert view.read("big", ["k1"]) == -1
    assert view.read("big", ["k2"]) == 2  # second delta not yet applied
    assert catalog.view(2).read("big", ["k2"]) == -2
    assert catalog.read("big", ["k99999"]) == 99999


# ---------------------------------------------------------------------------
# 7. Interleaved styles, moves, revocations and deletions
# ---------------------------------------------------------------------------


def test_interleaved_operations_keep_accurate_provenance():
    system = CangpanSystem(
        tables={
            "src": {
                "a.b": 5,
                "a": {"b": 3},
                "item": {"id": "A", "name": "A"},
            },
            "dst": {},
        }
    )

    # Two key styles queried before anything moves.
    assert system.read("a.b", table="src") == 3
    assert system.read(["a.b"], table="src") == 5

    system.adopt_object("A", "src", ["item"], name="A")
    ref1 = system.publish_reference("p1", "A")
    ref2 = system.publish_reference("p2", "A")

    # Interleave: a style query, a move with partial signatures, a style query.
    assert system.read(["a.b"], table="src") == 5
    system.request_move("A", "src", "dst", "BATCH-I", source_path=["item"], target_path=["A"])
    system.sign_move("BATCH-I", "source")
    assert system.move_status("BATCH-I") == "in_transit"
    assert system.read(["a.b"], table="src") == 5  # old version unchanged
    system.sign_move("BATCH-I", "target")
    assert system.move_status("BATCH-I") == "formal"

    # Revoke one reference; the other stays bound to A's new identity.
    system.revoke_reference(ref1.reference_id)
    assert system.resolve_reference(ref2.reference_id).valid
    assert not system.resolve_reference(ref1.reference_id).valid

    # B occupies A's old slot; deleting A invalidates the remaining reference.
    system.register_object("B", table="src", path=["item"], name="B")
    system.approve_delete("A")
    assert not system.resolve_reference(ref2.reference_id).valid
    assert system.get_object("B").is_active

    # Provenance for A and B never crosses.
    a_types = [e["event_type"] for e in system.official_provenance("A")]
    b_events = system.ledger.lineage("B")
    assert "move_committed" in a_types and "object_deleted" in a_types
    assert all(e.object_id == "B" for e in b_events)
    assert "object_deleted" not in [e.event_type for e in b_events]

    # Both key styles remain distinct sources throughout.
    keys = [entry.source_key for entry in system.signbook.sources]
    assert ("dotted", ("a", "b")) in keys
    assert ("list", ("a.b",)) in keys


# ---------------------------------------------------------------------------
# 8. Public API aliases and module-level helpers
# ---------------------------------------------------------------------------


def test_facade_aliases_are_same_implementation():
    assert cp.Warehouse is cp.CangpanSystem
    assert cp.Inventory is cp.CangpanSystem
    assert cp.Cangpan is cp.CangpanSystem
    assert cp.WarehouseSystem is cp.CangpanSystem
    assert cp.SignLedger is cp.SourceLedger
    assert cp.Catalog is VersionedCatalog
    assert cp.ReportBook is cp.ReportBook


def test_factory_functions():
    system = cp.create_system({"t": {"x": 1}})
    assert isinstance(system, CangpanSystem)
    assert system.read(["x"], table="t") == 1
    assert isinstance(cp.build_warehouse(), CangpanSystem)
    assert isinstance(cp.load_inventory(), CangpanSystem)


def test_subsystem_direct_usage():
    catalog = VersionedCatalog()
    catalog.add_table("t", {"k": {"v": 1}})
    assert catalog.read("t", "k.v") == 1
    assert catalog.read("t", ["k", "v"]) == 1
    assert catalog.read("t", ["k"], default=None) == {"v": 1}
