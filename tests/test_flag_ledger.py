# Released subject to the New BSD License
# Please see http://en.wikipedia.org/wiki/BSD_licenses

"""
Tests for the flag ledger: UID attribution for flag/EXPUNGE responses
recorded during a listening window.

All tests replay recorded sessions through a local stand-in; no mailbox
is ever contacted.
"""

import unittest

from imapclient.flag_ledger import (
    Definite,
    FlagLedger,
    LedgerBook,
    LedgerConflictError,
    Pending,
    RecordingStandIn,
    UidSet,
)

# Trusted UID set for the worked example: the two middle positions draw
# from {20, 25, 30}; positions 1 and 4 are pre-approved as 10 and 40.
EXAMPLE_INTERVALS = [(20, 20), (25, 25), (30, 30)]
EXAMPLE_KNOWN = {1: 10, 4: 40}

FLAG_LINE = b"* 2 FETCH (FLAGS (\\Seen))"
EXPUNGE_LINE = b"* 1 EXPUNGE"
UID25_LINE = b"* 2 FETCH (FLAGS (\\Seen) UID 25)"
UID30_LINE = b"* 2 FETCH (FLAGS (\\Seen) UID 30)"


def make_ledger():
    return FlagLedger(
        uidvalidity=777,
        exists=4,
        uid_intervals=EXAMPLE_INTERVALS,
        known_uids=EXAMPLE_KNOWN,
    )


def replay(ledger, lines):
    return RecordingStandIn(lines).feed(ledger)


class TestWorkedExample(unittest.TestCase):
    def test_late_uid_pins_earlier_flag(self):
        ledger = make_ledger()
        flag, expunge, uid_fetch = replay(
            ledger, [FLAG_LINE, EXPUNGE_LINE, UID25_LINE]
        )

        # Every response is mapped to its original position: the last
        # FETCH at seq 2 refers to original position 3 because the
        # EXPUNGE shifted the sequence numbers first.
        self.assertEqual((flag.kind, flag.position), ("flag", 2))
        self.assertEqual((expunge.kind, expunge.position), ("expunge", 1))
        self.assertEqual((uid_fetch.kind, uid_fetch.position), ("uid_fetch", 3))
        self.assertEqual(uid_fetch.uid, 25)

        # The flag response can only belong to UID 20.
        resolution = ledger.resolve(flag)
        self.assertIsInstance(resolution, Definite)
        self.assertEqual(resolution.uid, 20)

        # The definite answer comes with re-checkable recorded evidence.
        self.assertIn(UID25_LINE, resolution.verifying_responses)
        self.assertIn(FLAG_LINE, resolution.verifying_responses)

        # The expunge removed UID 10.
        resolution = ledger.resolve(expunge)
        self.assertIsInstance(resolution, Definite)
        self.assertEqual(resolution.uid, 10)

    def test_flag_stays_pending_until_uid_arrives(self):
        ledger = make_ledger()
        (flag,) = replay(ledger, [FLAG_LINE])

        # Before any UID response the flag may still be 20 or 25 (30
        # would leave no room for position 3 below the anchor 40).
        resolution = ledger.resolve(flag)
        self.assertIsInstance(resolution, Pending)
        self.assertEqual(resolution.possible, UidSet([(20, 20), (25, 25)]))

        # The later UID response does not change which response was
        # received earlier, but it finally pins its identity down.
        replay(ledger, [EXPUNGE_LINE, UID25_LINE])
        resolution = ledger.resolve(flag)
        self.assertIsInstance(resolution, Definite)
        self.assertEqual(resolution.uid, 20)

    def test_ambiguous_flag_gets_two_complete_assignments(self):
        ledger = make_ledger()
        flag, _, _ = replay(ledger, [FLAG_LINE, EXPUNGE_LINE, UID30_LINE])

        resolution = ledger.resolve(flag)
        self.assertIsInstance(resolution, Pending)
        self.assertEqual(resolution.possible, UidSet([(20, 20), (25, 25)]))

        first, second = resolution.assignments
        self.assertEqual(first.as_dict(), {1: 10, 2: 20, 3: 30, 4: 40})
        self.assertEqual(second.as_dict(), {1: 10, 2: 25, 3: 30, 4: 40})
        # The two assignments are genuine, complete and disagree exactly
        # where the pending response sits.
        self.assertNotEqual(first.uid_at(2), second.uid_at(2))

    def test_conflicting_uids_report_both_pieces_of_evidence(self):
        ledger = make_ledger()
        events = replay(ledger, [FLAG_LINE, EXPUNGE_LINE, UID25_LINE, UID30_LINE])

        # Both UID responses landed on original position 3.
        self.assertEqual(events[2].position, 3)
        self.assertEqual(events[3].position, 3)

        # The earlier anchor is not overwritten by the later response.
        self.assertEqual(ledger.anchor_at(3).uid, 25)

        conflicts = ledger.conflicts()
        self.assertEqual(len(conflicts), 1)
        (conflict,) = conflicts
        self.assertEqual([a.uid for a in conflict.evidence], [25, 30])
        self.assertEqual(
            [a.raw for a in conflict.evidence], [UID25_LINE, UID30_LINE]
        )

        # Resolving anything in an inconsistent window raises and
        # carries the incompatible evidence.
        with self.assertRaises(LedgerConflictError) as caught:
            ledger.resolve(events[0])
        (conflict,) = caught.exception.conflicts
        self.assertEqual([a.uid for a in conflict.evidence], [25, 30])


class TestWindows(unittest.TestCase):
    def test_reselect_starts_a_fresh_window(self):
        book = LedgerBook()
        first = book.select(777, 4, EXAMPLE_INTERVALS, EXAMPLE_KNOWN)
        replay(first, [FLAG_LINE, EXPUNGE_LINE, UID25_LINE])
        self.assertEqual(first.resolve(0).uid, 20)

        # Re-SELECT with a changed UIDVALIDITY: a new ledger starts.
        second = book.select(999, 4, EXAMPLE_INTERVALS, EXAMPLE_KNOWN)
        self.assertIs(book.current, second)
        self.assertEqual(len(book.windows), 2)
        self.assertEqual(second.events, ())

        # The old window is closed for recording but stays queryable.
        with self.assertRaises(RuntimeError):
            first.record_line(FLAG_LINE)
        self.assertEqual(first.resolve(0).uid, 20)

    def test_equal_uidvalidity_still_does_not_backfill(self):
        book = LedgerBook()
        first = book.select(777, 4, EXAMPLE_INTERVALS, EXAMPLE_KNOWN)
        (flag,) = replay(first, [FLAG_LINE])
        self.assertIsInstance(first.resolve(flag), Pending)

        # Same UIDVALIDITY value: the new window's evidence must not
        # leak into the old ledger.
        second = book.select(777, 4, EXAMPLE_INTERVALS, EXAMPLE_KNOWN)
        replay(second, [EXPUNGE_LINE, UID25_LINE])
        self.assertIsInstance(first.resolve(flag), Pending)
        self.assertEqual(len(second.events), 2)


class TestSequenceMapping(unittest.TestCase):
    def test_positions_follow_each_expunge(self):
        ledger = FlagLedger(1, 5, [(1, 1000)])
        events = replay(
            ledger,
            [
                b"* 2 EXPUNGE",
                b"* 2 EXPUNGE",
                b"* 1 FETCH (FLAGS () UID 7)",
                b"* 2 FETCH (FLAGS (\\Seen))",
            ],
        )
        # Sequence numbers are interpreted against the mailbox state at
        # the moment each response arrived, never against the final one.
        self.assertEqual([e.position for e in events], [2, 3, 1, 4])
        self.assertEqual(ledger.resolve(events[3]).possible, UidSet([(10, 999)]))
        self.assertEqual(ledger.resolve(events[0]).possible, UidSet([(8, 997)]))

    def test_out_of_range_sequence_rejected(self):
        ledger = FlagLedger(1, 2, [(1, 100)])
        with self.assertRaises(ValueError):
            ledger.record_line(b"* 3 FETCH (FLAGS ())")
        ledger.record_line(b"* 2 EXPUNGE")
        with self.assertRaises(ValueError):
            ledger.record_line(b"* 2 EXPUNGE")

    def test_unsupported_response_rejected(self):
        ledger = FlagLedger(1, 2, [(1, 100)])
        for line in (b"* 2 EXISTS", b"* OK still here", b"* 1 RECENT"):
            with self.assertRaises(ValueError):
                ledger.record_line(line)


class TestConsistencyChecks(unittest.TestCase):
    def test_non_increasing_known_uids_conflict(self):
        ledger = FlagLedger(1, 3, [(1, 100)], {1: 50, 2: 40})
        (conflict,) = ledger.conflicts()
        self.assertEqual([a.uid for a in conflict.evidence], [50, 40])

    def test_uid_outside_trusted_set_conflicts(self):
        ledger = FlagLedger(1, 3, [(10, 100)])
        replay(ledger, [b"* 1 FETCH (FLAGS () UID 5)"])
        (conflict,) = ledger.conflicts()
        self.assertEqual(conflict.evidence[0].uid, 5)

    def test_trusted_set_too_small_conflicts(self):
        ledger = FlagLedger(1, 4, [(10, 11)], {1: 10, 4: 40})
        (conflict,) = ledger.conflicts()
        self.assertIn("cannot fill", conflict.reason)


class TestLongMailbox(unittest.TestCase):
    def test_sparse_storage_and_interval_answers(self):
        # A window over 100 million messages: only anchors, intervals
        # and events are stored, and answers come back as intervals.
        ledger = FlagLedger(1, 100_000_000, [(100, 199), (1000, 10 ** 9)], {1: 42})
        (flag,) = replay(ledger, [b"* 50000000 FETCH (FLAGS (\\Seen))"])

        resolution = ledger.resolve(flag)
        self.assertIsInstance(resolution, Pending)
        self.assertEqual(resolution.possible, UidSet([(50_000_898, 950_000_000)]))

        # The two witness assignments are complete but lazy: only
        # anchored and event positions are materialised.
        first, second = resolution.assignments
        self.assertEqual(first.uid_at(1), 42)
        self.assertEqual(first.uid_at(50_000_000), 50_000_898)
        self.assertEqual(second.uid_at(50_000_000), 950_000_000)
        self.assertEqual(set(first.explicit()), {1, 50_000_000})

        # Nothing proportional to the mailbox size is ever stored.
        self.assertEqual(len(ledger.events), 1)
        self.assertIsNotNone(ledger.anchor_at(1))


class TestStandIn(unittest.TestCase):
    def test_idle_check_mimics_imapclient(self):
        standin = RecordingStandIn([FLAG_LINE, EXPUNGE_LINE])
        responses = standin.idle_check()
        self.assertEqual(
            responses,
            [(2, b"FETCH", (b"FLAGS", (b"\\Seen",))), (1, b"EXPUNGE")],
        )
        self.assertEqual(standin.idle_check(), [])

        # Parsed responses feed the ledger exactly like a live client's
        # idle_check() result would.
        ledger = make_ledger()
        standin = RecordingStandIn([FLAG_LINE, EXPUNGE_LINE, UID25_LINE])
        events = ledger.record_responses(standin.idle_check())
        self.assertEqual([e.position for e in events], [2, 1, 3])
        self.assertEqual(ledger.resolve(events[0]).uid, 20)


if __name__ == "__main__":
    unittest.main()
