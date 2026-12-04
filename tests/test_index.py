# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the BSD License. See the LICENSE file in the root of this repository
# for complete details.

from __future__ import annotations

import pytest

from packaging.index import (
    InvalidCursor,
    ReleaseArchive,
    ReleaseIndex,
    UnknownRevision,
)
from packaging.specifiers import SpecifierSet


def record_numbers(page):
    return tuple(record.archive_number for record in page.records)


def native_numbers(index, spec, start, stop, prereleases):
    revision = index.archive.snapshot()
    records = [
        record
        for record in revision.records[start:stop]
        if record.archive_number in revision.active_numbers
    ]
    return tuple(
        record.archive_number
        for record in SpecifierSet(spec).filter(
            records, prereleases=prereleases, key=lambda r: r.version
        )
    )


def versions(index, spec, start=0, stop=None, prereleases=None):
    return [
        record.version
        for record in index.filter(spec, start, stop, prereleases)
    ]


class TestArchive:
    def test_append_preserves_order_numbers_and_literals(self):
        archive = ReleaseArchive(["1.0", "1.0", "01.0", "1.0"])
        assert [(r.archive_number, r.version, r.position) for r in archive.records] == [
            (1, "1.0", 0),
            (2, "1.0", 1),
            (3, "01.0", 2),
            (4, "1.0", 3),
        ]
        assert len(archive) == 4

    def test_duplicate_versions_are_not_merged(self):
        index = ReleaseIndex(["1.0", "1.0"])
        assert [r.archive_number for r in index.filter("==1.0")] == [1, 2]

    def test_each_mutation_creates_a_revision(self):
        archive = ReleaseArchive(["1.0", "1.1"])
        before = archive.revision
        archive.retract(2, approved_by="reviewer")
        after_retract = archive.revision
        archive.restore(2, approved_by="reviewer")

        assert before == 2
        assert after_retract == 3
        assert archive.revision == 4
        assert [r.number for r in archive.revisions] == [0, 1, 2, 3, 4]

    def test_retract_and_restore_by_archive_number(self):
        archive = ReleaseArchive(["1.0", "1.0", "1.0"])
        archive.retract(2)
        archive.restore(2)
        assert archive.active_records[1].archive_number == 2
        assert archive.withdrawn_records == ()

    def test_old_revision_is_immutable(self):
        archive = ReleaseArchive(["1.0", "1.1"])
        old = archive.snapshot(2)
        archive.append("1.2")
        assert [r.version for r in old.records] == ["1.0", "1.1"]
        assert old.record_count == 2

    def test_unknown_revision_and_record(self):
        archive = ReleaseArchive(["1.0"])
        with pytest.raises(UnknownRevision):
            archive.snapshot(99)
        with pytest.raises(KeyError):
            archive.record(99)


class TestQueryParity:
    def test_prerelease_shards_filter_as_one_unit(self):
        index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])

        assert versions(index, ">=1.2.3") == ["1.7"]
        assert versions(index, ">=1.2.3", stop=2) == ["1.8a1", "1.9b1"]

    def test_retraction_makes_prereleases_the_result(self):
        # A duplicate final supplies a second page from the same pinned query.
        index = ReleaseIndex(["1.8a1", "1.9b1", "1.7", "1.7"])
        first = index.query(">=1.2.3", page_size=1)
        old_cursor = first.next_cursor
        assert old_cursor is not None
        index.retract(3, approved_by="reviewer")
        # The new revision has one remaining final release in range.
        assert versions(index, ">=1.2.3") == ["1.7"]

        # The signed cursor still pages the revision it pinned.
        old = index.page(old_cursor)
        assert old.versions == ("1.7",)
        assert old.revision == first.revision

    def test_interval_limited_to_first_shard_falls_back(self):
        index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])
        page = index.query(">=1.2.3", 0, 2, page_size=10)
        assert page.versions == ("1.8a1", "1.9b1")
        assert page.fallback

    def test_equal_normalized_versions_keep_literals(self):
        index = ReleaseIndex(["01.0", "1.0"])
        assert [r.archive_number for r in index.filter("==1.0")] == [1, 2]

    def test_arbitrary_equality_uses_raw_literal(self):
        index = ReleaseIndex(["01.0", "1.0", "01.0.0"])
        assert [r.version for r in index.filter("===01.0")] == ["01.0"]

    def test_arbitrary_string_is_case_insensitive_like_native(self):
        index = ReleaseIndex(["wat", "WAT", "1.0"])
        assert [r.version for r in index.filter("===wat")] == ["wat", "WAT"]

    def test_unparsable_records_pass_only_when_matching(self):
        index = ReleaseIndex(["wat", "1.0"])
        assert versions(index, "") == ["wat", "1.0"]
        assert versions(index, ">=1.0") == ["1.0"]

    @pytest.mark.parametrize(
        ("spec", "prereleases"),
        [
            ("", None),
            ("", True),
            ("", False),
            (">=1.0", None),
            (">=1.0", True),
            (">=1.0", False),
            (">=1.0a1", None),
            ("==1.0a1", None),
            ("===01.0", None),
            ("==1.0.*", None),
            ("!=1.0a1", None),
        ],
    )
    def test_matches_native_filter(self, spec, prereleases):
        values = ["1.0", "01.0", "1.0a1", "1.1b1", "1.1", "1.2a1", "wat"]
        index = ReleaseIndex(values)
        got = record_numbers(index.query(spec, prereleases=prereleases))
        want = native_numbers(index, spec, 0, len(values), prereleases)
        assert got == want


class TestPaging:
    def test_pages_cover_whole_filtered_result(self):
        values = ["1.0", "1.1", "1.0a1", "1.2", "1.2a1"]
        index = ReleaseIndex(values)
        pages = list(index.scan(">=1.0", page_size=2))
        flattened = [record.archive_number for page in pages for record in page.records]
        assert flattened == list(native_numbers(index, ">=1.0", 0, len(values), None))
        assert all(page.done is False for page in pages[:-1])
        assert pages[-1].done

    def test_cursor_pins_revision_and_range(self):
        index = ReleaseIndex(["1.0", "1.1", "1.2", "1.3"])
        first = index.query(">=1.0", 1, 3, page_size=1)
        second = index.page(first.next_cursor)
        assert first.range == (1, 3)
        assert second.range == (1, 3)
        assert second.revision == first.revision

    def test_old_cursor_still_pages_old_revision_after_retract(self):
        index = ReleaseIndex(["1.0", "1.1", "1.2", "1.3"])
        first = index.query(">=1.0", page_size=1)
        index.retract(3, approved_by="reviewer")
        assert versions(index, ">=1.0") == ["1.0", "1.1", "1.3"]

        page = index.page(first.next_cursor)
        assert page.versions == ("1.1",)
        assert page.revision == first.revision

    def test_cursor_tampering_is_rejected(self):
        index = ReleaseIndex(["1.0", "1.1"])
        cursor = index.query(">=1.0", page_size=1).next_cursor
        assert cursor is not None
        with pytest.raises(InvalidCursor):
            index.page(str(cursor) + "x")

    def test_cursor_from_other_secret_is_rejected(self):
        a = ReleaseIndex(["1.0", "1.1"], secret=b"a")
        b = ReleaseIndex(["1.0", "1.1"], secret=b"b")
        cursor = a.query(">=1.0", page_size=1).next_cursor
        with pytest.raises(InvalidCursor):
            b.page(cursor)

    def test_cursor_from_unknown_revision(self):
        index = ReleaseIndex(["1.0"])
        page = index.query(">=1.0", page_size=1)
        assert page.next_cursor is None

    def test_page_size_override(self):
        index = ReleaseIndex(["1.0", "1.1", "1.2", "1.3"])
        first = index.query(">=1.0", page_size=1)
        second = index.page(first.next_cursor, page_size=2)
        assert second.versions == ("1.1", "1.2")
        assert second.next_cursor is not None


class TestExplanation:
    def test_suppressed_prerelease_has_final_evidence(self):
        index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])
        page = index.query(">=1.2.3", page_size=10)
        assert [r.version for r in page.suppressed] == ["1.8a1", "1.9b1"]
        assert [r.version for r in page.final_evidence] == ["1.7"]
        for decision in page.decisions:
            assert decision.suppressed
            assert decision.evidence == page.final_evidence

    def test_fallback_has_no_final_evidence(self):
        index = ReleaseIndex(["1.8a1", "1.9b1"])
        page = index.query(">=1.2.3", page_size=10)
        assert page.fallback
        assert page.final_evidence == ()
        assert page.reason == "prerelease fallback: no final release in range"

    def test_explicit_prerelease_true_is_not_fallback(self):
        index = ReleaseIndex(["1.0a1"])
        page = index.query(">=1.0a1", prereleases=True)
        assert page.fallback is False
        assert page.decisions[0].admitted
        assert page.decisions[0].reason == "explicit prereleases=True"

    def test_explicit_false_explains_suppression(self):
        index = ReleaseIndex(["1.0a1", "1.0"])
        page = index.query(">=1.0a1", prereleases=False)
        assert page.suppressed[0].version == "1.0a1"
        assert page.reason_for(1) == "prereleases=False"
        assert page.reason_for(2) is None

    def test_page_reason_inspection_survives_paging(self):
        index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])
        page = index.query(">=1.2.3", page_size=1)
        assert page.explain().reason_for(1) == "final release in range"


def test_build_index_helper():
    from packaging.index import build_index

    index = build_index(["1.0", "1.0"])
    assert index.records[0].archive_number == 1
    assert index.records[1].archive_number == 2


def test_archive_snapshot_interval_skips_withdrawn():
    archive = ReleaseArchive(["1.0", "1.1", "1.2"])
    archive.retract(2)
    snapshot = archive.snapshot()
    assert [r.version for r in snapshot.interval(0, 3)] == ["1.0", "1.2"]


def test_explicit_archive_number_never_collides_with_default():
    archive = ReleaseArchive()
    archive.append("1.0", archive_number=100)
    record = archive.append("1.1")
    assert record.archive_number == 101
    assert archive.record(101).version == "1.1"


def test_cursor_secret_property_allows_repinning():
    first = ReleaseIndex(["1.0", "1.1"], secret=b"shared")
    second = ReleaseIndex(["1.0", "1.1"], secret=first.secret)
    cursor = first.query(">=1.0", page_size=1).next_cursor
    assert second.page(cursor).versions == ("1.1",)


def test_archive_copy_is_independent():
    import copy

    archive = ReleaseArchive(["1.0", "1.1"])
    clone = copy.copy(archive)
    clone.append("1.2")
    assert len(archive.records) == 2
    assert len(clone.records) == 3
    assert clone.snapshot(2).records[0].version == "1.0"


def test_index_copy_is_independent():
    import copy

    index = ReleaseIndex(["1.0", "1.1"])
    clone = copy.copy(index)
    clone.append("1.2")
    assert len(index.records) == 2
    assert len(clone.records) == 3
    assert clone.query(">=1.0").versions == ("1.0", "1.1", "1.2")
