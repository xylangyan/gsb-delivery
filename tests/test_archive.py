"""Tests for the multi-branch archive ingest logic.

The fixture data retells the intake story: two branch libraries (甲 and 乙)
both number an item "K", one record names 乙/K in a full address while another
only names the bare key "K", a later correction binds that key to 甲/K, and
finally 乙 withdraws its K.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from pyzotero import _archive
from pyzotero._archive import (
    ARCHIVE_FORMAT,
    ARCHIVE_VERSION,
    Archive,
    ArchiveError,
    ItemRef,
    Relation,
    load_archive,
)

BRANCHES = ["甲", "乙"]


def document(*batches: dict) -> dict:
    return {
        "format": ARCHIVE_FORMAT,
        "version": ARCHIVE_VERSION,
        "branches": BRANCHES,
        "batches": list(batches),
    }


# First intake: r1 names 乙/K in full; r2 only names the bare key K.
FIRST_BATCH = {
    "received": 1,
    "records": [
        {
            "key": "r1",
            "branch": "乙",
            "voucher": "v1",
            "source": "乙/book1",
            "items": [
                {"key": "book1", "branch": "乙", "data": {"title": "First book"}},
                {"key": "K", "branch": "乙", "data": {"title": "B K"}},
            ],
            "relations": [
                {"predicate": "dc:replaces", "target": "乙/K"},
            ],
        },
        {
            "key": "r2",
            "branch": "乙",
            "voucher": "v2",
            "source": "乙/book2",
            "items": [
                {"key": "book2", "branch": "乙", "data": {"title": "Second book"}},
            ],
            "relations": [
                {"predicate": "dc:relation", "target": "K"},
            ],
        },
    ],
}

# Second intake: 甲 registers its own K and a voucher corrects r2 onto 甲/K.
SECOND_BATCH = {
    "received": 2,
    "records": [
        {
            "key": "r3",
            "branch": "甲",
            "voucher": "v3",
            "items": [
                {"key": "K", "branch": "甲", "data": {"title": "A K"}},
            ],
            "corrects": [
                {
                    "record": "r2",
                    "predicate": "dc:relation",
                    "was": "K",
                    "target": "甲/K",
                    "voucher": "v3",
                },
            ],
        },
    ],
}

# Third intake: 乙 cancels its K.
THIRD_BATCH = {
    "received": 3,
    "records": [
        {
            "key": "r4",
            "branch": "乙",
            "withdrawals": ["乙/K"],
        },
    ],
}


@pytest.fixture
def story_archive() -> Archive:
    archive = Archive(BRANCHES)
    archive.ingest_document(document(FIRST_BATCH, SECOND_BATCH, THIRD_BATCH))
    return archive


@pytest.fixture
def first_intake() -> Archive:
    archive = Archive(BRANCHES)
    archive.ingest_document(document(FIRST_BATCH))
    return archive


class TestFirstIntake:
    def test_full_address_binds_to_named_branch(self, first_intake):
        relation = first_intake.relations()[0]
        assert relation.source_record == "r1"
        assert relation.target == ItemRef("乙", "K")
        assert relation.raw_target == "乙/K"

    def test_bare_key_stays_pending_even_when_only_one_branch_has_it(
        self, first_intake
    ):
        # Only 乙/K exists at this point, but the bare key must not auto-bind.
        pending = first_intake.relations()[1]
        assert pending.source_record == "r2"
        assert pending.target is None
        assert pending.raw_target == "K"

    def test_pending_edge_is_not_followable(self, first_intake):
        targets = {edge.target for edge in first_intake.citations()}
        assert ItemRef("乙", "K") in targets
        assert len(first_intake.citations()) == 1

    def test_search_returns_only_live_item(self, first_intake):
        assert first_intake.search("K") == [ItemRef("乙", "K")]

    def test_bare_key_excluded_from_resolved_view(self, first_intake):
        resolved = first_intake.relations(include_unresolved=False)
        assert [r.source_record for r in resolved] == ["r1"]


class TestCorrection:
    @pytest.fixture
    def corrected(self) -> Archive:
        archive = Archive(BRANCHES)
        archive.ingest_document(document(FIRST_BATCH, SECOND_BATCH))
        return archive

    def test_bare_key_now_bound_to_correcting_branch(self, corrected):
        edge = next(r for r in corrected.relations() if r.source_record == "r2")
        assert edge.target == ItemRef("甲", "K")
        assert edge.corrected_from == "K"
        assert edge.corrected_by == "r3"
        assert edge.voucher == "v3"

    def test_explicit_branch_edge_is_left_untouched(self, corrected):
        edge = next(r for r in corrected.relations() if r.source_record == "r1")
        assert edge.predicate == "dc:replaces"
        assert edge.target == ItemRef("乙", "K")
        assert edge.corrected_by is None

    def test_opposite_directions_are_not_collapsed_into_one_edge(self, corrected):
        edges = corrected.relations()
        expected_targets = {ItemRef("甲", "K"), ItemRef("乙", "K")}
        assert len(edges) == len(expected_targets)
        assert {edge.target for edge in edges} == expected_targets
        assert all(edge.target is not None for edge in edges)

    def test_superseded_version_is_kept_in_history(self, corrected):
        history = corrected.history()
        assert len(history) == 1
        old = history[0]
        assert old.source_record == "r2"
        assert old.target is None
        assert old.raw_target == "K"

    def test_both_edges_followable_while_both_items_live(self, corrected):
        assert {edge.target for edge in corrected.citations()} == {
            ItemRef("甲", "K"),
            ItemRef("乙", "K"),
        }

    def test_search_sees_both_branches(self, corrected):
        assert set(corrected.search("K")) == {
            ItemRef("甲", "K"),
            ItemRef("乙", "K"),
        }

    def test_provenance_points_at_the_correcting_voucher(self, corrected):
        edges = corrected.provenance("甲/K")
        assert len(edges) == 1
        assert edges[0].source_record == "r2"
        assert edges[0].voucher == "v3"

    def test_correction_requires_full_address(self):
        archive = Archive(BRANCHES)
        archive.ingest_document(document(FIRST_BATCH))
        bad_batch = {
            "received": 2,
            "records": [
                {
                    "key": "r3",
                    "branch": "甲",
                    "items": [{"key": "K", "branch": "甲"}],
                    "corrects": [
                        {"record": "r2", "predicate": "dc:relation", "target": "K"},
                    ],
                }
            ],
        }
        with pytest.raises(ArchiveError, match="full branch address"):
            archive.ingest_document(document(bad_batch))

    def test_correction_of_unknown_record_fails(self):
        archive = Archive(BRANCHES)
        archive.ingest_document(document(FIRST_BATCH))
        bad_batch = {
            "received": 2,
            "records": [
                {
                    "key": "r3",
                    "branch": "甲",
                    "corrects": [
                        {
                            "record": "nope",
                            "predicate": "dc:relation",
                            "target": "甲/K",
                        },
                    ],
                }
            ],
        }
        with pytest.raises(ArchiveError, match="unknown record"):
            archive.ingest_document(document(bad_batch))


class TestWithdrawal:
    def test_search_hides_withdrawn_item_by_default(self, story_archive):
        assert story_archive.search("K") == [ItemRef("甲", "K")]
        assert set(story_archive.search("K", include_withdrawn=True)) == {
            ItemRef("甲", "K"),
            ItemRef("乙", "K"),
        }

    def test_withdrawn_item_remains_in_the_archive(self, story_archive):
        ref = ItemRef("乙", "K")
        assert not story_archive.is_active(ref)
        assert story_archive.item(ref).data == {"title": "B K"}
        assert story_archive.item(ref).record_key == "r1"

    def test_withdrawn_edge_drops_out_of_citations(self, story_archive):
        followable = story_archive.citations()
        assert len(followable) == 1
        assert followable[0].target == ItemRef("甲", "K")
        assert followable[0].source_record == "r2"

    def test_withdrawn_edge_is_still_asserted_and_traceable(self, story_archive):
        edges = story_archive.provenance("乙/K")
        assert [edge.source_record for edge in edges] == ["r1"]
        assert edges[0].voucher == "v1"
        assert edges[0].raw_target == "乙/K"
        # The full assertion list keeps the historical fact too.
        assert any(edge.source_record == "r1" for edge in story_archive.relations())

    def test_withdrawn_item_cannot_be_reregistered(self, story_archive):
        bad_batch = {
            "received": 4,
            "records": [
                {
                    "key": "r5",
                    "branch": "乙",
                    "items": [{"key": "K", "branch": "乙", "data": {}}],
                }
            ],
        }
        with pytest.raises(ArchiveError, match="withdrawn"):
            story_archive.ingest_document(document(bad_batch))

    def test_correction_does_not_revive_a_withdrawn_relation(self):
        # Withdraw 乙/K first, then try to correct r1 back onto it.
        archive = Archive(BRANCHES)
        archive.ingest_document(document(FIRST_BATCH, THIRD_BATCH))
        late_batch = {
            "received": 4,
            "records": [
                {
                    "key": "r5",
                    "branch": "乙",
                    "corrects": [
                        {
                            "record": "r1",
                            "predicate": "dc:replaces",
                            "target": "乙/K",
                        }
                    ],
                }
            ],
        }
        archive.ingest_document(document(late_batch))
        assert archive.citations() == []
        # The corrected assertion survives for provenance, but stays inactive.
        edge = next(r for r in archive.relations() if r.source_record == "r1")
        assert edge.target == ItemRef("乙", "K")
        assert not archive.is_active(edge.target)


class TestLoading:
    def test_load_from_single_file(self, tmp_path, story_archive):
        path = tmp_path / "archive.json"
        path.write_text(
            json.dumps(document(FIRST_BATCH, SECOND_BATCH, THIRD_BATCH)),
            encoding="utf-8",
        )
        loaded = load_archive(path)
        assert loaded.search("K") == story_archive.search("K")
        assert len(loaded.relations()) == len(story_archive.relations())

    def test_load_directory_merges_documents_in_filename_order(self, tmp_path):
        (tmp_path / "01-first.json").write_text(
            json.dumps(document(FIRST_BATCH)), encoding="utf-8"
        )
        (tmp_path / "02-second.json").write_text(
            json.dumps(document(SECOND_BATCH, THIRD_BATCH)), encoding="utf-8"
        )
        loaded = load_archive(tmp_path)
        assert loaded.search("K") == [ItemRef("甲", "K")]
        edge = next(r for r in loaded.relations() if r.source_record == "r2")
        assert edge.target == ItemRef("甲", "K")

    def test_missing_file(self, tmp_path):
        with pytest.raises(ArchiveError):
            load_archive(tmp_path / "nope.json")

    def test_empty_directory(self, tmp_path):
        with pytest.raises(ArchiveError, match="No JSON documents"):
            load_archive(tmp_path)

    def test_bad_json(self, tmp_path):
        path = tmp_path / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ArchiveError, match="not valid JSON"):
            load_archive(path)

    def test_document_must_be_a_json_object(self, tmp_path):
        path = tmp_path / "list.json"
        path.write_text("[]", encoding="utf-8")
        with pytest.raises(ArchiveError, match="JSON object"):
            load_archive(path)

    def test_document_needs_branches_list(self, tmp_path):
        path = tmp_path / "nobranch.json"
        path.write_text(json.dumps({"format": ARCHIVE_FORMAT}), encoding="utf-8")
        with pytest.raises(ArchiveError, match="'branches' list"):
            load_archive(path)

    def test_unreadable_file_is_archive_error(self, tmp_path, monkeypatch):
        path = tmp_path / "archive.json"
        path.write_text("{}", encoding="utf-8")

        def fail(*args: object, **kwargs: object) -> None:
            raise OSError

        monkeypatch.setattr(pathlib.Path, "read_text", fail)
        with pytest.raises(ArchiveError, match="Could not read"):
            load_archive(path)


class TestValidation:
    def test_archive_needs_branches(self):
        with pytest.raises(ArchiveError, match="at least one branch"):
            Archive([])

    def test_duplicate_branch_names_rejected(self):
        with pytest.raises(ArchiveError, match="Duplicate branch"):
            Archive(["甲", "甲"])

    def test_unknown_branch_rejected(self):
        archive = Archive(BRANCHES)
        bad = document(
            {
                "received": 1,
                "records": [
                    {"key": "r", "branch": "丙", "items": [{"key": "K"}]},
                ],
            }
        )
        with pytest.raises(ArchiveError, match="Unknown branch"):
            archive.ingest_document(bad)

    def test_unknown_format_rejected(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="format"):
            archive.ingest_document({"format": "something-else", "branches": BRANCHES})

    def test_unsupported_version_rejected(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="version"):
            archive.ingest_document(
                {
                    "format": ARCHIVE_FORMAT,
                    "version": ARCHIVE_VERSION + 1,
                    "branches": BRANCHES,
                    "batches": [],
                }
            )

    def test_branch_list_must_match(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="do not match"):
            archive.ingest_document(
                {
                    "format": ARCHIVE_FORMAT,
                    "version": ARCHIVE_VERSION,
                    "branches": ["甲"],
                    "batches": [],
                }
            )

    def test_document_needs_batch_list(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="'batches' list"):
            archive.ingest_document(
                {
                    "format": ARCHIVE_FORMAT,
                    "version": ARCHIVE_VERSION,
                    "branches": BRANCHES,
                }
            )

    def test_batch_needs_records(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="non-empty 'records'"):
            archive.ingest_batch({"records": []})

    def test_record_needs_a_key(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="needs a string 'key'"):
            archive.ingest_batch({"records": [{"branch": "甲"}]})

    def test_item_needs_a_key(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="item without a key"):
            archive.ingest_batch(
                {"records": [{"key": "r", "items": [{"branch": "甲"}]}]}
            )

    def test_item_needs_a_branch(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="has no branch"):
            archive.ingest_batch({"records": [{"key": "r", "items": [{"key": "K"}]}]})

    def test_relation_needs_predicate_and_target(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="needs a predicate"):
            archive.ingest_batch(
                {"records": [{"key": "r", "relations": [{"target": "甲/K"}]}]}
            )
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="needs a target"):
            archive.ingest_batch(
                {"records": [{"key": "r", "relations": [{"predicate": "dc:relation"}]}]}
            )

    def test_ambiguous_correction_needs_a_was_selector(self):
        archive = Archive(BRANCHES)
        archive.ingest_batch(
            {
                "records": [
                    {
                        "key": "r",
                        "relations": [
                            {"predicate": "dc:relation", "target": "K"},
                            {"predicate": "dc:relation", "target": "L"},
                        ],
                    }
                ]
            }
        )
        ambiguous = {
            "records": [
                {
                    "key": "c",
                    "corrects": [
                        {"record": "r", "predicate": "dc:relation", "target": "甲/K"}
                    ],
                }
            ]
        }
        with pytest.raises(ArchiveError, match="several relations"):
            archive.ingest_batch(ambiguous)
        # Adding the original wording selects exactly one edge.
        archive.ingest_batch(
            {
                "records": [
                    {
                        "key": "c2",
                        "corrects": [
                            {
                                "record": "r",
                                "predicate": "dc:relation",
                                "was": "K",
                                "target": "甲/K",
                            }
                        ],
                    }
                ]
            }
        )
        edge = next(
            relation
            for relation in archive.relations()
            if relation.raw_target == "甲/K"
        )
        assert edge.target == ItemRef("甲", "K")
        assert edge.corrected_by == "c2"

    def test_correction_without_matching_relation_fails(self):
        archive = Archive(BRANCHES)
        archive.ingest_batch(
            {
                "records": [
                    {
                        "key": "r",
                        "relations": [{"predicate": "dc:replaces", "target": "乙/K"}],
                    }
                ]
            }
        )
        with pytest.raises(ArchiveError, match="finds no"):
            archive.ingest_batch(
                {
                    "records": [
                        {
                            "key": "c",
                            "corrects": [
                                {
                                    "record": "r",
                                    "predicate": "dc:relation",
                                    "target": "甲/K",
                                }
                            ],
                        }
                    ]
                }
            )

    def test_duplicate_record_key_rejected(self):
        archive = Archive(BRANCHES)
        batch = {
            "records": [
                {"key": "r", "branch": "甲", "items": [{"key": "K", "branch": "甲"}]},
                {"key": "r", "branch": "甲", "items": [{"key": "L", "branch": "甲"}]},
            ]
        }
        with pytest.raises(ArchiveError, match="Duplicate record key"):
            archive.ingest_batch(batch)

    def test_duplicate_item_ref_rejected(self):
        archive = Archive(BRANCHES)
        archive.ingest_batch(
            {"records": [{"key": "r", "items": [{"key": "K", "branch": "甲"}]}]}
        )
        with pytest.raises(ArchiveError, match="already registered"):
            archive.ingest_batch(
                {"records": [{"key": "s", "items": [{"key": "K", "branch": "甲"}]}]}
            )

    def test_withdrawal_of_unknown_item_rejected(self):
        archive = Archive(BRANCHES)
        with pytest.raises(ArchiveError, match="unknown item"):
            archive.ingest_batch({"records": [{"key": "r", "withdrawals": ["甲/K"]}]})

    def test_bare_address_cannot_be_turned_into_ref(self):
        with pytest.raises(ArchiveError, match="full branch address"):
            _archive._as_ref("K")


class TestItemAndRecordAccess:
    def test_branches_are_exposed(self):
        assert Archive(BRANCHES).branches == tuple(BRANCHES)

    def test_item_ref_round_trips_to_address(self):
        assert str(ItemRef("甲", "K")) == "甲/K"
        assert _archive._as_ref("甲/K") == ItemRef("甲", "K")

    def test_record_exposes_items_and_relations(self, story_archive):
        record = story_archive.record("r3")
        assert record.branch == "甲"
        assert record.voucher == "v3"
        assert record.item_refs == (ItemRef("甲", "K"),)
        assert len(record.relation_ids) == 0

    def test_items_filtered_by_branch(self, story_archive):
        live_a = story_archive.items(branch="甲")
        assert {item.ref for item in live_a} == {ItemRef("甲", "K")}
        all_b = story_archive.items(branch="乙", include_withdrawn=True)
        assert ItemRef("乙", "K") in {item.ref for item in all_b}

    def test_relation_is_immutable(self, story_archive):
        relation = story_archive.relations()[0]
        assert isinstance(relation, Relation)
        with pytest.raises(AttributeError):
            relation.target = ItemRef("甲", "K")  # type: ignore[misc]

    def test_relation_source_defaults_to_record_source(self):
        archive = Archive(BRANCHES)
        archive.ingest_batch(
            {
                "records": [
                    {
                        "key": "r",
                        "branch": "乙",
                        "source": "乙/book1",
                        "voucher": "v",
                        "relations": [
                            {"predicate": "dc:replaces", "target": "乙/K"},
                            {
                                "predicate": "dc:relation",
                                "source": "乙/book2",
                                "target": "甲/K",
                            },
                        ],
                    }
                ]
            }
        )
        edges = archive.relations()
        assert edges[0].source == ItemRef("乙", "book1")
        assert edges[0].voucher == "v"
        # A relation-level source overrides the record-level one.
        assert edges[1].source == ItemRef("乙", "book2")

    def test_history_empty_without_corrections(self, first_intake):
        assert first_intake.history() == []
