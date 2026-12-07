#!/usr/bin/env python

"""Tests for the multi-ticket sized ZipStream export office.

The vocabulary used in these tests mirrors the export-office model:

- a "source" is an incoming document registered by its declared length,
- a "ticket" is a sized zip delivery order with a frozen member manifest,
- the "spool" is the local buffer that lets a shared source be iterated once.
"""

import io
import zipfile

import pytest

import zipstream.ng as ng
from zipstream.tickets import (
    Member,
    SourceError,
    TicketOffice,
)


################################
# Test helpers
################################


class TrackingSources:
    """Builds registered sources and records how often each one is opened."""

    def __init__(self, office):
        self.office = office
        self.data = {}
        self.opens = {}

    def add(self, source_id, payload, *, fail_after=None):
        self.data[source_id] = payload
        self.opens[source_id] = 0

        if fail_after is None:
            def opener():
                self.opens[source_id] += 1
                for i in range(0, len(payload), 7):
                    yield payload[i:i + 7]
        else:
            def opener():
                self.opens[source_id] += 1
                yield payload[:fail_after]
                raise IOError("source {!r} died mid-read".format(source_id))

        self.office.register_source(source_id, len(payload), opener)
        return payload

    def assert_opened_once(self, *source_ids):
        for source_id in source_ids:
            assert self.opens[source_id] == 1

    def assert_never_opened(self, *source_ids):
        for source_id in source_ids:
            assert self.opens[source_id] == 0


def _read_zip(blob):
    return zipfile.ZipFile(io.BytesIO(blob))


def _is_complete_zip(blob):
    """A delivery only counts if the bytes form a complete, readable zip."""
    try:
        with _read_zip(blob):
            return True
    except zipfile.BadZipFile:
        return False


@pytest.fixture
def office():
    return TicketOffice()


@pytest.fixture
def sources(office):
    return TrackingSources(office)


################################
# Issuing: lengths registered up front, no content read
################################


def test_issue_registers_lengths_without_reading_sources(sources):
    """Issuing both tickets computes a length from declared sizes only."""
    sources.add("A", b"a" * 10)
    sources.add("B", b"b" * 4096)
    sources.add("C", b"c" * 20)

    old = sources.office.issue("old", [Member("A", "a.txt", "old A"), Member("B", "b.bin", "old B")])
    new = sources.office.issue("new", [Member("B", "renamed/b.bin", "new B"), Member("C", "c.txt", "new C")])

    # Two tickets issued, each with a known positive length, nothing read yet.
    assert old.length > 0 and new.length > 0
    sources.assert_never_opened("A", "B", "C")

    # The two versions freeze different, independent manifests.
    assert [m.arcname for m in old.members] == ["a.txt", "b.bin"]
    assert [m.arcname for m in new.members] == ["renamed/b.bin", "c.txt"]
    assert old.members[1].comment == b"old B"
    assert new.members[0].comment == b"new B"


def test_duplicate_ids_are_rejected(sources):
    sources.add("A", b"a")
    sources.office.issue("t", [Member("A", "a")])

    with pytest.raises(ValueError):
        sources.office.register_source("A", 1, lambda: (b"",))
    with pytest.raises(ValueError):
        sources.office.issue("t", [Member("A", "a")])

    with pytest.raises(KeyError):
        sources.office.issue("unknown", [Member("missing", "x")])

    with pytest.raises(ValueError):
        sources.office.issue("empty", [])


################################
# Two complete versions from a single iteration of the shared source
################################


def test_two_versions_share_one_source_iteration(sources):
    """Both tickets deliver in full; the shared source is opened exactly once."""
    payload_b = b"".join(bytes([i % 256]) for i in range(5000))
    sources.add("A", b"alpha")
    sources.add("B", payload_b)
    sources.add("C", b"gamma")

    old = sources.office.issue(
        "old",
        [Member("A", "a.txt", "old A note"), Member("B", "b.bin", "old B note")],
        comment=b"old ledger",
    )
    new = sources.office.issue(
        "new",
        [Member("B", "b-renamed.bin", "new B note"), Member("C", "c.txt", "new C note")],
        comment=b"new ledger",
    )

    old_blob = b"".join(old.stream())
    new_blob = b"".join(new.stream())

    assert old.delivered and new.delivered
    assert len(old_blob) == old.length
    assert len(new_blob) == new.length

    # B was iterated a single time even though both tickets consumed it.
    sources.assert_opened_once("A", "B", "C")

    old_zip = _read_zip(old_blob)
    new_zip = _read_zip(new_blob)

    # Each version keeps its own fixed member order, names and comments.
    assert old_zip.namelist() == ["a.txt", "b.bin"]
    assert new_zip.namelist() == ["b-renamed.bin", "c.txt"]
    assert old_zip.comment == b"old ledger"
    assert new_zip.comment == b"new ledger"
    assert old_zip.getinfo("b.bin").comment == b"old B note"
    assert new_zip.getinfo("b-renamed.bin").comment == b"new B note"

    # The shared bytes are identical, the extra member is unique to the new ticket.
    assert old_zip.read("b.bin") == payload_b
    assert new_zip.read("b-renamed.bin") == payload_b
    assert new_zip.read("c.txt") == b"gamma"


################################
# Cancellation of one ticket must not break the other on the same source
################################


def test_cancelled_ticket_lets_other_complete_shared_source(sources):
    """Old ticket reads A fully, only part of B, then cancels. The new ticket
    still delivers complete B and C while B is opened a single time."""
    payload_b = b"b" * 8000
    sources.add("A", b"a" * 100)
    sources.add("B", payload_b)
    sources.add("C", b"c" * 50)

    old = sources.office.issue(
        "old",
        [Member("A", "a.txt", "old A note"), Member("B", "b.bin", "old B note")],
        comment=b"old ledger",
    )
    new = sources.office.issue(
        "new",
        [Member("B", "b-renamed.bin", "new B note"), Member("C", "c.txt", "new C note")],
        comment=b"new ledger",
    )

    # Old ticket: full A, then only a couple of B chunks before cancelling.
    partial = b"".join(old.send_member())  # A fully sent
    assert old.current.arcname == "a.txt"
    b_gen = old.send_member()
    for index, chunk in enumerate(b_gen):
        partial += chunk
        if index == 1:
            break
    old.cancel()

    assert old.cancelled
    assert not old.delivered
    # A partial stream with no central directory is not a deliverable receipt.
    assert not _is_complete_zip(partial)

    # A was fully consumed once; B was opened to start the (aborted) member.
    sources.assert_opened_once("A")
    assert sources.opens["B"] == 1
    # The extra member approved only on the new ticket is still closed at this point.
    sources.assert_never_opened("C")

    # The old ledger still records its own frozen metadata and the A it sent.
    assert old.members[0].comment == b"old A note"
    assert old.members[1].arcname == "b.bin"
    assert old._zs.num_streamed() == 1

    # A cancelled ticket cannot be turned into a delivery afterwards.
    with pytest.raises(RuntimeError):
        b"".join(old.stream())

    # The other receiver, already holding the new ticket, finishes the job.
    new_blob = b"".join(new.stream())
    assert new.delivered
    assert len(new_blob) == new.length
    assert _is_complete_zip(new_blob)

    new_zip = _read_zip(new_blob)
    assert new_zip.namelist() == ["b-renamed.bin", "c.txt"]
    assert new_zip.getinfo("b-renamed.bin").comment == b"new B note"
    assert new_zip.getinfo("c.txt").comment == b"new C note"
    assert new_zip.comment == b"new ledger"
    assert new_zip.read("b-renamed.bin") == payload_b
    assert new_zip.read("c.txt") == b"c" * 50

    # B lived once: the cancellation did not rewind or re-consume it, and C
    # only opened when the new ticket actually sent it.
    sources.assert_opened_once("A", "B", "C")


def test_cancel_then_resend_same_ticket_is_blocked(sources):
    sources.add("A", b"a")
    ticket = sources.office.issue("t", [Member("A", "a")])
    ticket.cancel()
    with pytest.raises(RuntimeError):
        b"".join(ticket.send_member())
    with pytest.raises(RuntimeError):
        b"".join(ticket.finish())


def test_cancel_after_delivery_is_rejected(sources):
    sources.add("A", b"a")
    ticket = sources.office.issue("t", [Member("A", "a")])
    b"".join(ticket.stream())
    assert ticket.delivered
    with pytest.raises(RuntimeError):
        ticket.cancel()


################################
# A source that breaks mid-read taints every ticket depending on it
################################


def test_failed_source_breaks_dependent_tickets_only(sources):
    """B dies halfway. Both tickets that need B cannot finish; the ticket built
    from a different source still delivers normally."""
    sources.add("B", b"b" * 1000, fail_after=123)
    sources.add("I", b"independent bytes")

    t1 = sources.office.issue("t1", [Member("B", "b1.bin")])
    t2 = sources.office.issue("t2", [Member("B", "b2.bin")])
    t3 = sources.office.issue("t3", [Member("I", "i.txt")])

    # First dependent ticket triggers the single, failing read.
    with pytest.raises(SourceError) as exc1:
        b"".join(t1.stream())
    assert isinstance(exc1.value.__cause__, IOError)

    # The spool keeps the tainted state instead of re-opening B.
    assert sources.office.spool.state("B") == "failed"
    assert sources.opens["B"] == 1

    # The second dependent ticket fails the same way without another iteration.
    with pytest.raises(SourceError):
        b"".join(t2.stream())
    assert sources.opens["B"] == 1
    assert not t1.delivered and not t2.delivered

    # A ticket that never depended on B is unaffected and delivers.
    blob = b"".join(t3.stream())
    assert t3.delivered
    assert len(blob) == t3.length
    zf = _read_zip(blob)
    assert zf.namelist() == ["i.txt"]
    assert zf.read("i.txt") == b"independent bytes"
    sources.assert_opened_once("I")


def test_failed_source_during_partial_send_cannot_be_delivered(sources):
    """A failure raised while streaming a member leaves no usable receipt."""
    sources.add("B", b"b" * 500, fail_after=50)
    ticket = sources.office.issue("t", [Member("B", "b.bin", "note")])

    collected = bytearray()
    with pytest.raises(SourceError):
        for chunk in ticket.send_member():
            collected += chunk

    assert not ticket.delivered
    assert not _is_complete_zip(bytes(collected))


################################
# Per-ticket Zip64 tails via the library's controllable threshold
################################


def test_each_ticket_gets_its_own_zip64_tail(monkeypatch, sources):
    """Lowering the library threshold makes only the oversized ticket emit the
    Zip64 end-of-central-directory records; the small one stays classic."""
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 100)
    monkeypatch.setattr(ng, "ZIP64_LIMIT", 100)

    big = b"z" * 500
    small = b"q" * 10
    sources.add("B", big)
    sources.add("S", small)

    big_ticket = sources.office.issue("big", [Member("B", "big.bin", "big note")])
    small_ticket = sources.office.issue("small", [Member("S", "small.txt")])

    big_blob = b"".join(big_ticket.stream())
    small_blob = b"".join(small_ticket.stream())

    # Sized lengths stay exact even with Zip64 bookkeeping in play.
    assert len(big_blob) == big_ticket.length
    assert len(small_blob) == small_ticket.length

    # The Zip64 locator (PK\x06\x07) and record (PK\x06\x06) are per-ticket.
    assert b"PK\x06\x07" in big_blob and b"PK\x06\x06" in big_blob
    assert b"PK\x06\x07" not in small_blob and b"PK\x06\x06" not in small_blob

    big_zip = _read_zip(big_blob)
    small_zip = _read_zip(small_blob)
    assert big_zip.getinfo("big.bin").extract_version == zipfile.ZIP64_VERSION
    assert big_zip.getinfo("big.bin").comment == b"big note"
    assert big_zip.read("big.bin") == big
    assert small_zip.getinfo("small.txt").extract_version == zipfile.DEFAULT_VERSION
    assert small_zip.read("small.txt") == small
