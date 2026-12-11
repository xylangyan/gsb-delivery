import pytest
from whoosh import fields
from whoosh.filedb.filestore import RamStorage
from whoosh.qparser import QueryParser
from whoosh.util.testing import TempIndex
from whoosh.writing import UpdateConflictError


def make_schema():
    return fields.Schema(
        id=fields.ID(unique=True, stored=True),
        cabinet=fields.ID(unique=True, stored=True),
        title=fields.TEXT(stored=True),
        # The description is analyzed and vectored but never stored.
        body=fields.TEXT(stored=False, vector=True),
    )


def setup_index():
    schema = make_schema()
    ix = RamStorage().create_index(schema)
    with ix.writer() as w:
        w.add_document(
            id="A",
            cabinet="p",
            title="Alpha device",
            body="the red door is open now and red again",
        )
        w.add_document(
            id="B",
            cabinet="q",
            title="Beta device",
            body="the blue door is closed now",
        )
        w.add_document(
            id="C",
            cabinet="r",
            title="C device",
            body="green door stays here",
        )
    return ix, schema


def test_swap_and_renew_preserves_description_hits():
    ix, schema = setup_index()

    def positions_of(searcher, device_id):
        dn = searcher.document_number(id=device_id)
        vector = searcher.vector(dn, "body")
        result = {}
        while vector.is_active():
            result[vector.id()] = vector.value_as("positions")
            vector.next()
        return result

    # Snapshot the original positional vectors to compare against later.
    with ix.searcher() as s:
        original_positions_a = positions_of(s, "A")
        original_positions_b = positions_of(s, "B")

    old_searcher = ix.searcher()
    assert old_searcher.document(cabinet="p")["id"] == "A"
    assert old_searcher.document(cabinet="q")["id"] == "B"

    with ix.writer() as w:
        # A and B swap cabinets in one approval; A also gets a title renewal.
        w.update_document(id="A", cabinet="q")
        w.update_document(id="B", cabinet="p")
        w.update_document(id="A", title="Alpha renamed")

    with ix.searcher() as s:
        # Each cabinet resolves to exactly one device, now swapped.
        assert s.document(cabinet="p")["id"] == "B"
        assert s.document(cabinet="q")["id"] == "A"
        assert len(list(s.document_numbers(cabinet="p"))) == 1
        assert len(list(s.document_numbers(cabinet="q"))) == 1

        # Only the explicitly written title changed.
        assert s.document(id="A")["title"] == "Alpha renamed"
        assert s.document(id="B")["title"] == "Beta device"

        qp = QueryParser("body", schema=schema)
        # Old phrase queries still match the real original devices.
        assert [r["id"] for r in s.search(qp.parse('"red door"'))] == ["A"]
        assert [r["id"] for r in s.search(qp.parse('"blue door"'))] == ["B"]
        # A phrase spanning a removed stop word keeps working.
        assert [r["id"] for r in s.search(qp.parse('"door open"'))] == ["A"]

        # Term frequencies survive (red appears twice in A).
        dn_a = s.document_number(id="A")
        dn_b = s.document_number(id="B")
        assert dict(s.vector_as("frequency", dn_a, "body"))["red"] == 2
        assert dict(s.vector_as("frequency", dn_b, "body"))["blue"] == 1

        # Positional vectors are carried over byte-for-byte.
        assert positions_of(s, "A") == original_positions_a
        assert positions_of(s, "B") == original_positions_b

        # The description text itself is never stored.
        assert "body" not in s.stored_fields(dn_a)
        assert "body" not in s.stored_fields(dn_b)

        # The uninvolved device keeps everything.
        assert s.document(cabinet="r")["id"] == "C"
        assert [r["id"] for r in s.search(qp.parse('"green door"'))] == ["C"]

    # A searcher opened before the approval keeps reading the old version.
    assert old_searcher.document(cabinet="p")["id"] == "A"
    assert old_searcher.document(cabinet="q")["id"] == "B"
    assert old_searcher.document(id="A")["title"] == "Alpha device"
    old_searcher.close()

    # A freshly opened searcher reads the new version.
    with ix.searcher() as s:
        assert s.document(cabinet="q")["id"] == "A"
        assert s.document(cabinet="p")["id"] == "B"


def test_occupied_cabinet_conflict_rejects_whole_batch():
    ix, schema = setup_index()
    generation = ix.latest_generation()

    with pytest.raises(UpdateConflictError):
        with ix.writer() as w:
            # Device C tries to take cabinet q, already held by A after the
            # successful swap in the previous test is not present here; q is
            # currently held by B.
            w.update_document(id="C", cabinet="q")

    # Nothing was published: the previous complete version remains.
    assert ix.latest_generation() == generation
    with ix.searcher() as s:
        assert s.document(cabinet="p")["id"] == "A"
        assert s.document(cabinet="q")["id"] == "B"
        assert s.document(cabinet="r")["id"] == "C"
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"blue door"'))] == ["B"]


def test_unknown_field_rejects_batch():
    ix, _ = setup_index()
    generation = ix.latest_generation()

    with pytest.raises(Exception):
        with ix.writer() as w:
            w.update_document(id="A", not_a_permitted_field="x")

    assert ix.latest_generation() == generation
    with ix.searcher() as s:
        assert s.document(id="A")["title"] == "Alpha device"


def test_free_cabinet_and_title_only_keep_queries():
    ix, schema = setup_index()

    with ix.writer() as w:
        # An unused (free) cabinet is a legal reassignment.
        w.update_document(id="C", cabinet="z")
    with ix.writer() as w:
        # A title-only renewal must not touch the description index.
        w.update_document(id="B", title="Beta renamed")

    with ix.searcher() as s:
        assert s.document(cabinet="z")["id"] == "C"
        assert s.document(cabinet="r") is None
        assert s.document(id="B")["title"] == "Beta renamed"
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"red door"'))] == ["A"]
        assert [r["id"] for r in s.search(qp.parse('"blue door"'))] == ["B"]


def test_repeated_words_and_positions_survive():
    schema = fields.Schema(
        id=fields.ID(unique=True, stored=True),
        cabinet=fields.ID(unique=True, stored=True),
        body=fields.TEXT(stored=False, vector=True),
    )
    ix = RamStorage().create_index(schema)
    with ix.writer() as w:
        w.add_document(id="A", cabinet="p", body="door door door red door")

    with ix.writer() as w:
        w.update_document(id="A", cabinet="z")

    with ix.searcher() as s:
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"door door"'))] == ["A"]
        assert [r["id"] for r in s.search(qp.parse('"door red door"'))] == ["A"]
        dn = s.document_number(id="A")
        vector = s.vector(dn, "body")
        positions = {}
        while vector.is_active():
            positions[vector.id()] = vector.value_as("positions")
            vector.next()
        assert positions["door"] == [0, 1, 2, 4]
        assert dict(s.vector_as("frequency", dn, "body"))["door"] == 4


def test_swap_is_order_independent():
    ix, schema = setup_index()
    with ix.writer() as w:
        # Reverse order relative to the swap scenario.
        w.update_document(id="B", cabinet="p")
        w.update_document(id="A", cabinet="q")

    with ix.searcher() as s:
        assert s.document(cabinet="p")["id"] == "B"
        assert s.document(cabinet="q")["id"] == "A"
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"red door"'))] == ["A"]
        assert [r["id"] for r in s.search(qp.parse('"blue door"'))] == ["B"]


def test_cancel_publishes_nothing():
    ix, schema = setup_index()
    generation = ix.latest_generation()

    w = ix.writer()
    w.update_document(id="A", cabinet="z")
    w.cancel()

    assert ix.latest_generation() == generation
    with ix.searcher() as s:
        assert s.document(cabinet="p")["id"] == "A"
        assert s.document(cabinet="z") is None
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"red door"'))] == ["A"]


def test_only_affected_documents_are_rewritten():
    schema = make_schema()
    ix = RamStorage().create_index(schema)
    with ix.writer() as w:
        for i in range(100):
            w.add_document(
                id=f"D{i}",
                cabinet=f"c{i}",
                title=f"t{i}",
                body=f"word{i} alpha",
            )
    w = ix.writer()
    w.add_document(id="X", cabinet="cx", title="xt", body="special phrase here")
    w.commit(merge=False)

    big_segment = max(ix._segments(), key=lambda seg: seg.doc_count_all())
    big_id = big_segment.segment_id()
    assert big_segment.doc_count_all() == 100

    with ix.writer() as w:
        w.update_document(id="X", cabinet="cnew")

    surviving = {seg.segment_id(): seg.doc_count_all() for seg in ix._segments()}
    # The large, unrelated segment survives unchanged rather than being rebuilt.
    assert surviving.get(big_id) == 100

    with ix.searcher() as s:
        assert s.doc_count() == 101
        assert s.document(cabinet="cnew")["id"] == "X"
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"special phrase"'))] == ["X"]


def test_persistence_full_success_or_full_old_version():
    schema = make_schema()
    with TempIndex(schema, "updateatomic") as ix:
        with ix.writer() as w:
            w.add_document(id="A", cabinet="p", title="a", body="red door")
            w.add_document(id="B", cabinet="q", title="b", body="blue door")

        with ix.writer() as w:
            w.update_document(id="A", cabinet="q")
            w.update_document(id="B", cabinet="p")
            w.update_document(id="A", title="a2")

        reopened = ix.storage.open_index(indexname="updateatomic", schema=schema)
        generation = reopened.latest_generation()
        with reopened.searcher() as s:
            assert s.document(cabinet="q")["id"] == "A"
            assert s.document(cabinet="p")["id"] == "B"
            assert s.document(id="A")["title"] == "a2"
            qp = QueryParser("body", schema=schema)
            assert [r["id"] for r in s.search(qp.parse('"red door"'))] == ["A"]

        with pytest.raises(UpdateConflictError):
            with reopened.writer() as w:
                w.update_document(id="A", cabinet="p")  # collides with B

        after = ix.storage.open_index(indexname="updateatomic", schema=schema)
        assert after.latest_generation() == generation
        with after.searcher() as s:
            assert s.document(cabinet="q")["id"] == "A"
            assert s.document(cabinet="p")["id"] == "B"


def test_new_document_cannot_take_occupied_cabinet():
    ix, _ = setup_index()
    generation = ix.latest_generation()

    with pytest.raises(UpdateConflictError):
        with ix.writer() as w:
            w.update_document(id="N", cabinet="p")  # p is already held by A

    assert ix.latest_generation() == generation

    # A new device using a free cabinet is fine and coexists with renewals.
    with ix.writer() as w:
        w.update_document(id="A", cabinet="z")
        w.update_document(id="N", cabinet="p")
    with ix.searcher() as s:
        assert s.document(cabinet="z")["id"] == "A"
        assert s.document(cabinet="p")["id"] == "N"
        assert s.doc_count() == 4


def test_none_value_leaves_field_untouched():
    schema = make_schema()
    ix = RamStorage().create_index(schema)
    with ix.writer() as w:
        w.add_document(id="A", cabinet="p", title="old", body="red door")

    with ix.writer() as w:
        w.update_document(id="A", cabinet=None)

    with ix.searcher() as s:
        assert s.document(id="A")["cabinet"] == "p"
        qp = QueryParser("body", schema=schema)
        assert [r["id"] for r in s.search(qp.parse('"red door"'))] == ["A"]
