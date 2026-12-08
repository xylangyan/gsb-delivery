import tempfile
import unittest
from pathlib import Path

from imapclient.offline import (
    Archive,
    ArchiveError,
    ConflictError,
    Key,
    MemoryLimitError,
    ReadAmplificationError,
    SignedAnchor,
    parse_recording,
    parse_transcript,
    query,
    reconcile,
    sparse_fetch,
)


BODY = Key("INBOX", None, 10, b"BODY[]")


def fetch(seq, uid, offset, literal, count=None):
    """Build one imaplib-style FETCH response with a literal."""

    if count is None:
        count = len(literal)
    selectors = b"BODY[]<%d>" % offset
    if uid is None:
        line = b"* %d FETCH (%s {%d}" % (seq, selectors, len(literal))
    else:
        line = b"* %d FETCH (UID %d %s {%d}" % (
            seq,
            uid,
            selectors,
            len(literal),
        )
    return [(line, literal), b")"]


def transcript(*responses):
    return [item for response in responses for item in response]


class TestParseRecording(unittest.TestCase):
    def test_imaplib_records(self):
        recording = parse_recording(
            transcript(fetch(1, 10, 0, b"hello", 5)), replay_id="r1", mailbox="INBOX"
        )
        self.assertEqual(len(recording.events), 1)
        event = recording.events[0]
        self.assertEqual(event.seq, 1)
        self.assertEqual(event.uid, 10)
        self.assertEqual(event.literals[b"BODY[]<0>"], b"hello")

    def test_raw_transcript(self):
        raw = (
            b"* OK [UIDVALIDITY 100] UIDs valid.\r\n"
            b"* 1 FETCH (UID 10 BODY[]<0> {5}\r\nhello BODY[]<5> {3}\r\nend)\r\n"
        )
        recording = parse_transcript(raw, replay_id="r1", mailbox="INBOX")
        self.assertEqual(recording.uidvalidity, 100)
        self.assertEqual(len(recording.events), 1)
        self.assertEqual(
            recording.events[0].literals,
            {b"BODY[]<0>": b"hello", b"BODY[]<5>": b"end"},
        )

    def test_raw_transcript_multiple_literals_and_uidvalidity_switch(self):
        raw = (
            b"* OK [UIDVALIDITY 100] UIDs valid.\r\n"
            b"* 1 FETCH (UID 10 BODY[]<0> {2}\r\nAA)\r\n"
            b"* OK [UIDVALIDITY 200] New generation.\r\n"
            b"* 1 FETCH (UID 10 BODY[]<0> {2}\r\nBB)\r\n"
        )
        recording = parse_transcript(raw, replay_id="r1", mailbox="INBOX")
        self.assertEqual([e.uidvalidity for e in recording.events], [100, 200])

    def test_truncated_literal_is_rejected(self):
        with self.assertRaisesRegex(ArchiveError, "truncated literal"):
            parse_transcript(
                b"* 1 FETCH (UID 10 BODY[]<0> {5}\r\nabc", replay_id="r1"
            )

    def test_untagged_fetch_prefix_is_stripped(self):
        recording = parse_recording(
            [(b"* 1 FETCH (UID 10 BODY[]<0> {2}", b"AA"), b")"], replay_id="r1"
        )
        self.assertEqual(recording.events[0].literals[b"BODY[]<0>"], b"AA")


class TestReconcile(unittest.TestCase):
    def test_overlapping_replays_confirm_agreed_bytes(self):
        first = parse_recording(
            transcript(fetch(1, 10, 0, b"abcd", 4)), replay_id="r1", mailbox="INBOX"
        )
        second = parse_recording(
            transcript(fetch(2, 10, 2, b"cdef", 4)), replay_id="r2", mailbox="INBOX"
        )
        result = reconcile(
            [first, second],
            anchors=[SignedAnchor(uid=10, size=6, mailbox="INBOX")],
        )
        self.assertEqual(result.bytes_for(BODY), b"abcdef")
        self.assertEqual(result.lookup(BODY, 2, 2), b"cd")
        segment = [s for s in result.segments(BODY) if s.offset == 0][0]
        self.assertEqual({s.replay_id for s in segment.sources}, {"r1"})
        overlapping = [s for s in result.segments(BODY) if s.offset == 2][0]
        self.assertEqual({s.replay_id for s in overlapping.sources}, {"r1", "r2"})

    def test_conflicting_bytes_are_reported_with_literals(self):
        first = parse_recording(
            transcript(fetch(1, 10, 0, b"abcd", 4)), replay_id="r1", mailbox="INBOX"
        )
        second = parse_recording(
            transcript(fetch(1, 10, 0, b"abce", 4)), replay_id="r2", mailbox="INBOX"
        )
        result = reconcile([first, second])
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual(conflict.offset, 3)
        self.assertEqual(conflict.values, (b"d", b"e"))
        self.assertEqual(conflict.sources[0].literal, b"abcd")
        self.assertEqual(conflict.sources[1].literal, b"abce")
        self.assertEqual(result.bytes_for(BODY), b"abc")
        self.assertIsNone(query(result, BODY, 3, 1))
        self.assertEqual(query(result, BODY, 0, 3), b"abc")

    def test_gap_between_fragments(self):
        recording = parse_recording(
            transcript(
                fetch(1, 10, 0, b"ab", 2),
                fetch(1, 10, 6, b"gh", 2),
            ),
            replay_id="r1",
            mailbox="INBOX",
        )
        result = reconcile(
            [recording], anchors=[SignedAnchor(uid=10, size=8, mailbox="INBOX")]
        )
        gaps = result.gaps_for(BODY)
        self.assertEqual([(g.offset, g.length) for g in gaps], [(2, 4)])
        with self.assertRaises(Exception):
            result.lookup(BODY, 0, 8)

    def test_multiple_sources_same_bytes_are_flagged(self):
        first = parse_recording(
            transcript(fetch(1, 10, 0, b"abcd", 4)), replay_id="r1", mailbox="INBOX"
        )
        second = parse_recording(
            transcript(fetch(2, 10, 0, b"abcd", 4)), replay_id="r2", mailbox="INBOX"
        )
        result = reconcile(
            [first, second], anchors=[SignedAnchor(uid=10, size=4, mailbox="INBOX")]
        )
        segments = result.segments(BODY)
        self.assertEqual(len(segments), 1)
        self.assertTrue(segments[0].multiple_sources)
        self.assertEqual(result.lookup(BODY, 0, 4), b"abcd")

    def test_same_sequence_later_another_uid_is_scoped_by_anchor(self):
        first = parse_recording(
            transcript(fetch(1, None, 0, b"aaaa", 4,)),
            replay_id="r1",
            mailbox="INBOX",
        )
        # A real sequence-number-only response has no UID literal.
        first = parse_recording(
            [(b"* 1 FETCH (BODY[]<0> {4}", b"aaaa"), b")"],
            replay_id="r1",
            mailbox="INBOX",
        )
        second = parse_recording(
            [(b"* 1 FETCH (BODY[]<0> {4}", b"bbbb"), b")"],
            replay_id="r2",
            mailbox="INBOX",
        )
        anchors = [
            SignedAnchor(uid=10, seq=1, replay_id="r1", uidvalidity=100),
            SignedAnchor(uid=20, seq=1, replay_id="r2", uidvalidity=100),
        ]
        result = reconcile([first, second], anchors=anchors)
        self.assertEqual(
            result.bytes_for(Key("INBOX", 100, 10, b"BODY[]")), b"aaaa"
        )
        self.assertEqual(
            result.bytes_for(Key("INBOX", 100, 20, b"BODY[]")), b"bbbb"
        )

    def test_no_uid_without_anchor_is_ignored(self):
        recording = parse_recording(
            [(b"* 1 FETCH (BODY[]<0> {4}", b"aaaa"), b")"],
            replay_id="r1",
            mailbox="INBOX",
        )
        result = reconcile([recording])
        self.assertEqual(result.confirmed, ())
        self.assertEqual(result.ignored[0].reason, "no-signed-uid")

    def test_stale_uidvalidity_responses_are_excluded(self):
        raw = (
            b"* OK [UIDVALIDITY 100] old\r\n"
            b"* 1 FETCH (UID 10 BODY[]<0> {2}\r\nAA)\r\n"
            b"* OK [UIDVALIDITY 200] new\r\n"
            b"* 1 FETCH (UID 10 BODY[]<0> {2}\r\nBB)\r\n"
        )
        recording = parse_transcript(raw, replay_id="r1", mailbox="INBOX")
        result = reconcile([recording], target_uidvalidities=[200])
        self.assertEqual(
            result.bytes_for(Key("INBOX", 200, 10, b"BODY[]")), b"BB"
        )
        self.assertEqual(
            result.bytes_for(Key("INBOX", 100, 10, b"BODY[]")), None
        )
        self.assertTrue(
            any("stale-uidvalidity" in item.reason for item in result.ignored)
        )

    def test_incomplete_replay_does_not_confirm(self):
        recording = parse_recording(
            transcript(fetch(1, 10, 0, b"abcd", 4)),
            replay_id="r1",
            mailbox="INBOX",
            complete=False,
        )
        result = reconcile([recording])
        self.assertEqual(result.confirmed, ())
        self.assertTrue(
            any(item.reason == "incomplete-replay" for item in result.ignored)
        )


class TestArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_versions_survive_restart_and_late_fragment(self):
        archive = Archive(self.root)
        archive.add_recording(
            parse_recording(
                transcript(fetch(1, 10, 0, b"abcd", 4)),
                replay_id="early",
                mailbox="INBOX",
            )
        )
        version_one = archive.commit(
            expected_sizes={Key("INBOX", None, 10, b"BODY[]"): 4}
        )
        self.assertEqual(
            archive.query(Key("INBOX", None, 10, b"BODY[]"), 0, 4), b"abcd"
        )

        archive.add_recording(
            parse_recording(
                transcript(fetch(2, 10, 0, b"abcdef", 6)),
                replay_id="late",
                mailbox="INBOX",
            )
        )
        version_two = archive.commit(
            expected_sizes={Key("INBOX", None, 10, b"BODY[]"): 6}
        )
        reopened = Archive(self.root)
        self.assertEqual(reopened.latest_version, version_two)
        self.assertEqual(
            reopened.query(Key("INBOX", None, 10, b"BODY[]"), 0, 4, version=version_one),
            b"abcd",
        )
        self.assertEqual(
            reopened.query(Key("INBOX", None, 10, b"BODY[]"), 0, 6, version=version_two),
            b"abcdef",
        )

    def test_unknown_version_is_rejected(self):
        archive = Archive(self.root)
        with self.assertRaisesRegex(ArchiveError, "unknown archive version"):
            archive.version(1)


class FakeClient:
    def __init__(self, payload, amplify=False):
        self.payload = payload
        self.amplify = amplify
        self.calls = []

    def fetch(self, uids, selectors):
        selector = selectors[0]
        match = __import__("re").search(r"<(\d+)\.(\d+)>", selector)
        offset = int(match.group(1))
        length = int(match.group(2))
        self.calls.append((selector, offset, length))
        data = self.payload if self.amplify else self.payload[offset : offset + length]
        return {uids[0]: {selector.encode("ascii"): data}}


class TestSparseFetch(unittest.TestCase):
    def test_only_requested_ranges_are_read(self):
        client = FakeClient(b"0123456789")
        result = sparse_fetch(
            client,
            10,
            "BODY[]",
            [(0, 3), (6, 2)],
            chunk_size=2,
            mailbox="INBOX",
            uidvalidity=100,
            verify=b"0123456789",
        )
        self.assertEqual(result.data, b"01267")
        self.assertEqual(result.read_bytes, 5)
        self.assertEqual(result.key, Key("INBOX", 100, 10, b"BODY[]"))
        self.assertTrue(result.verified)
        self.assertEqual(
            [call[0] for call in client.calls],
            ["BODY[]<0.2>", "BODY[]<2.1>", "BODY[]<6.2>"],
        )

    def test_request_larger_than_peak_limit_is_rejected(self):
        client = FakeClient(b"0123456789")
        with self.assertRaises(MemoryLimitError):
            sparse_fetch(client, 10, "BODY[]", [(0, 100)], max_peak=16)
        self.assertEqual(client.calls, [])

    def test_read_amplification_is_rejected(self):
        client = FakeClient(b"0123456789", amplify=True)
        with self.assertRaises(ReadAmplificationError):
            sparse_fetch(client, 10, "BODY[]", [(0, 2)], chunk_size=2)
        self.assertEqual(client.calls, [("BODY[]<0.2>", 0, 2)])

    def test_original_message_mismatch_is_rejected(self):
        client = FakeClient(b"0123456789")
        with self.assertRaisesRegex(ConflictError, "differ from the original"):
            sparse_fetch(
                client, 10, "BODY[]", [(0, 3)], verify=b"XXX3456789"
            )

    def test_verify_reader_only_reads_requested_slice(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            path = Path(tmp.name) / "message"
            path.write_bytes(b"0123456789")
            client = FakeClient(b"0123456789")
            result = sparse_fetch(client, 10, "BODY[]", [(4, 2)], verify=path)
            self.assertEqual(result.data, b"45")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
