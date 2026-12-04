# encoding: utf-8
"""
Scripted delivery regression for the offline cleaning chain around
mo_sql_parsing.

Run:

    .venv/bin/python -m unittest tests.test_delivery_regression -v
    .venv/bin/python tests/delivery_scenario.py   # human audit report

The suite covers:

* the canonical two-reel interleaved script (MySQL reel 甲 with a real
  ``DELIMITER $$`` switch, a double-quoted real literal, a cross-line comment
  carrying a whole-line fake switch, a half-received ``$$`` terminator, a
  SQL Server reel 乙 booking a ``$$`` double-quoted identifier under ``;``,
  resume with the terminator completion + a bad piece + a real switch back);
* exact original line/column/byte coordinates, chosen delimiter and dialect,
  hand-written syntax trees (cross-checked against the grammar's bypass
  single-statement entry and the old public ``parse``/``parse_mysql``/
  ``parse_sqlserver`` entries);
* receipt-driven restart recovery that replays the journal and inherits the
  unfinished pre-crash lexical buffer, with confirmed queries suppressed;
* equivalence under splitting at every byte boundary (two-char terminator,
  cross-line comment closure, and a Unicode field split mid-character);
* the frozen ``mo_sql_parsing.parse_delimiters`` splitter as a characterized
  co-subject (it is comment-blind and is fooled by the in-comment switch);
* mutation controls proving the tests catch the two likely cheatable
  implementations: one shared delimiter across reels, and restart that only
  re-feeds the latest chunk without the pre-boundary unfinished state.
"""

from __future__ import annotations

import codecs
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mo_sql_parsing.delivery import ChannelSession, DeliveryHub, RestartableDriver  # noqa: E402

try:  # run as `python -m unittest tests.test_delivery_regression`
    from tests.delivery_scenario import (  # noqa: E402
        A1_SQL,
        A1_TREE,
        A2_SQL,
        A2_TREE,
        A3_SQL,
        A3_TREE,
        A_FULL,
        B_SQL,
        B_TREE,
        audit_report,
        run_canonical,
        run_restart_scenario,
        run_to_pause,
        verify_canonical,
        verify_pause_checkpoint,
        verify_restart_recovery,
    )
except ImportError:  # pragma: no cover - direct script execution
    from delivery_scenario import (  # type: ignore  # noqa: E402
        A1_SQL,
        A1_TREE,
        A2_SQL,
        A2_TREE,
        A3_SQL,
        A3_TREE,
        A_FULL,
        B_SQL,
        B_TREE,
        audit_report,
        run_canonical,
        run_restart_scenario,
        run_to_pause,
        verify_canonical,
        verify_pause_checkpoint,
        verify_restart_recovery,
    )


# ---------------------------------------------------------------------------
# Mutation doubles: the two cheating implementations the suite must break.
# ---------------------------------------------------------------------------


class _SharedDelimiterHolder:
    def __init__(self) -> None:
        self.value = ";"


class _SharedDelimiterChannel(ChannelSession):
    """All reels read/write ONE delimiter cell (the cross-reel shared state)."""

    def __init__(self, name: str, dialect: str, holder: _SharedDelimiterHolder):
        self._holder = holder  # must exist before the base __init__ assigns delimiter
        super().__init__(name, dialect)

    @property
    def delimiter(self):  # type: ignore[override]
        return self._holder.value

    @delimiter.setter
    def delimiter(self, value: str) -> None:
        self._holder.value = value


class _SharedDelimiterHub(DeliveryHub):
    def __init__(self, dialects, confirmed=None):
        self.dialects = dict(dialects)
        self._holder = _SharedDelimiterHolder()
        self.channels = {
            name: _SharedDelimiterChannel(name, dialect, self._holder)
            for name, dialect in self.dialects.items()
        }
        if confirmed:
            for name, keys in confirmed.items():
                self.channels[name].confirmed_keys = set(keys)
        self.order = []


class _LastChunkRestartDriver(RestartableDriver):
    """Naive recovery: on restart, throw away all state and re-feed only the
    most recently received chunk -- no journal replay, no receipt keys."""

    def restart(self):  # type: ignore[override]
        self.restart_count += 1
        last_entry = self.journal[-1]
        self.hub = DeliveryHub(self.dialects)
        self.hub.feed(last_entry.channel, last_entry.data)
        return []


# ---------------------------------------------------------------------------


class TestCanonicalTwoReelDelivery(unittest.TestCase):
    def test_full_interleaved_script_manifest(self):
        driver = run_canonical()
        verify_canonical(driver)  # strict line/col/delimiter/dialect/tree/bad manifest

        session_a = driver.hub.channels["A"]
        session_b = driver.hub.channels["B"]
        self.assertIsNotNone(session_a.last_confirmed)
        self.assertEqual(session_a.last_confirmed.receipt_id, "A-Q03")
        self.assertEqual(session_b.last_confirmed.receipt_id, "B-Q01")
        self.assertEqual(len(driver.receipts), 4)
        self.assertEqual([r.receipt_id for r in driver.failures], ["A-E01"])

    def test_audit_report_carries_verified_facts(self):
        driver = run_canonical()
        report = audit_report(driver)
        self.assertIn("dialect=mysql", report)
        self.assertIn("dialect=sqlserver", report)
        self.assertIn("current_delimiter=';'", report)
        self.assertIn("A-Q01", report)
        self.assertIn("A-Q02", report)
        self.assertIn("A-Q03", report)
        self.assertIn("B-Q01", report)
        self.assertIn("start=2:1 (byte 13)", report)
        self.assertIn("start=8:1 (byte 158)", report)
        self.assertIn("start=10:1 (byte 214)", report)
        self.assertIn("error@10:17", report)
        self.assertIn("terminator@1:34", report)
        self.assertIn('"literal":"甲卷第一条：双引号里是真文字"', report.replace(" ", ""))
        self.assertIn('"value": "$$"', report)
        self.assertIn("DUP", report)

    def test_pause_checkpoint_books_b_while_a_half_terminated(self):
        driver = run_to_pause()
        verify_pause_checkpoint(driver)

        # Explicit receipt-level view of the pause window.
        a_receipts = [r for r in driver.receipts if r.channel == "A"]
        b_receipts = [r for r in driver.receipts if r.channel == "B"]
        self.assertEqual([r.key for r in a_receipts], [A1_SQL])
        self.assertEqual([r.key for r in b_receipts], [B_SQL])
        self.assertEqual(driver.hub.channels["A"].pending[-1], "$")


class TestReceiptDrivenRestartRecovery(unittest.TestCase):
    def test_restart_replays_journal_and_inherits_pending_state(self):
        driver = run_restart_scenario()
        verify_restart_recovery(driver)

    def test_manual_pause_then_restart_then_resume(self):
        driver = run_to_pause()
        verify_pause_checkpoint(driver)

        replayed = driver.restart()
        # Replay re-derives A1/B1 but receipts suppress re-delivery.
        self.assertTrue(any(r.kind == "duplicate" for r in replayed))
        self.assertEqual(driver.restart_count, 1)

        driver.run()
        driver.flush()
        verify_restart_recovery(driver)

    def test_resending_confirmed_block_after_restart_stays_idempotent(self):
        driver = run_restart_scenario()
        before_a = len([r for r in driver.receipts if r.channel == "A"])
        before_dups = len(driver.duplicates)

        driver.resend_chunk("A", "A0", event_id="post-restart-resend-A0")

        after_a = len([r for r in driver.receipts if r.channel == "A"])
        self.assertEqual(after_a, before_a)
        self.assertEqual(len(driver.duplicates), before_dups + 1)
        dup = driver.duplicates[-1]
        self.assertEqual(dup.kind, "duplicate")
        self.assertEqual(dup.key, A1_SQL)


class TestByteBoundaryEquivalence(unittest.TestCase):
    SAMPLES = [
        (
            "two-char-dollar-terminator",
            "mysql",
            "$$",
            "SELECT 'x$y' AS a\n$$\nSELECT 2 AS b\n$$\n",
        ),
        (
            "cross-line-comment-fake-switch-closure",
            "mysql",
            "$$",
            "/* head line\nDELIMITER ;\nfake switch inside comment */\n"
            "SELECT 1 AS c\n$$\n",
        ),
        (
            "unicode-field-mid-character",
            "sqlserver",
            ";",
            'SELECT "名前" AS [用户] FROM t;\n',
        ),
    ]

    @staticmethod
    def _manifest(session: ChannelSession):
        return [
            (
                record.kind,
                record.text.strip(),
                record.start.as_tuple() if record.start else None,
                record.end.as_tuple() if record.end else None,
                record.delimiter,
                record.tree,
                record.error_pos.as_tuple() if record.error_pos else None,
                (record.error or "").split(":", 1)[0] if record.error else None,
            )
            for record in session.records
        ]

    def _reference(self, dialect, delimiter, text):
        session = ChannelSession("ref", dialect, delimiter)
        session.feed(text.encode("utf-8"))
        session.flush()
        return self._manifest(session), session

    def test_every_byte_boundary_two_chunk_split_equivalent(self):
        for name, dialect, delimiter, text in self.SAMPLES:
            raw = text.encode("utf-8")
            reference, ref_session = self._reference(dialect, delimiter, text)
            self.assertTrue(reference, name)
            for boundary in range(len(raw) + 1):
                session = ChannelSession("split", dialect, delimiter)
                session.feed(raw[:boundary])
                session.feed(raw[boundary:])
                session.flush()
                self.assertEqual(
                    self._manifest(session),
                    reference,
                    msg=f"{name}: mismatch at byte boundary {boundary}/{len(raw)}",
                )

    def test_byte_by_byte_feeding_equivalent(self):
        for name, dialect, delimiter, text in self.SAMPLES:
            raw = text.encode("utf-8")
            reference, _ = self._reference(dialect, delimiter, text)
            session = ChannelSession("byte", dialect, delimiter)
            for byte in raw:
                session.feed(bytes([byte]))
            session.flush()
            self.assertEqual(self._manifest(session), reference, msg=name)

    def test_unicode_field_split_inside_multibyte_character(self):
        name, dialect, delimiter, text = self.SAMPLES[2]
        raw = text.encode("utf-8")
        marker = "名".encode("utf-8")  # E5 90 8D, a 3-byte field character
        marker_at = raw.find(marker)
        self.assertGreaterEqual(marker_at, 0)

        # Split after the LEAD byte: the first chunk alone is invalid UTF-8,
        # so the incremental decoder must buffer it and the next chunk must
        # complete the character instead of corrupting the field.
        split_at = marker_at + 1
        self.assertEqual(raw[split_at - 1] & 0xE0, 0xE0)  # 3-byte lead byte
        with self.assertRaises(UnicodeDecodeError):
            codecs.decode(raw[:split_at], "utf-8")

        reference, _ = self._reference(dialect, delimiter, text)
        session = ChannelSession("unicode-split", dialect, delimiter)
        session.feed(raw[:split_at])
        session.feed(raw[split_at:])
        session.flush()
        self.assertEqual(self._manifest(session), reference)

        # The Unicode sample really parses the field as the SQL Server name.
        _, ref_session = self._reference(dialect, delimiter, text)
        query = [r for r in ref_session.records if r.kind == "query"][0]
        self.assertEqual(query.tree, {"select": {"name": "用户", "value": "名前"}, "from": "t"})

    def test_comment_sample_never_honors_fake_switch(self):
        _, dialect, delimiter, text = self.SAMPLES[1]
        session = ChannelSession("comment", dialect, delimiter)
        session.feed(text.encode("utf-8"))
        session.flush()
        self.assertEqual(session.delimiter, "$$")
        queries = [r for r in session.records if r.kind == "query"]
        self.assertEqual(len(queries), 1)
        self.assertIn("DELIMITER ;", queries[0].text)  # preserved inside comment
        self.assertEqual(queries[0].tree, {"select": {"name": "c", "value": 1}})


class TestOldPublicEntryParity(unittest.TestCase):
    def test_ordinary_one_shot_selects_use_legacy_public_entry(self):
        from mo_sql_parsing import parse, parse_mysql, parse_sqlserver
        from mo_sql_parsing.delivery import parse_single

        # Clean one-shot SELECTs go through the OLD public entry (which itself
        # runs the frozen parse_delimiters); they must match the hand trees.
        self.assertEqual(
            parse_mysql('SELECT "甲卷第一条：双引号里是真文字" AS a_note'),
            A1_TREE,
        )
        self.assertEqual(
            parse_sqlserver('SELECT "$$" AS money FROM ledgers'),
            B_TREE,
        )
        self.assertEqual(parse("SELECT 3 AS a_third FROM z"), A3_TREE)

        # The bypass single-statement grammar entry agrees, including the
        # comment-bearing A1 frame that the frozen splitter cannot survive.
        self.assertEqual(parse_single("mysql", A1_SQL), A1_TREE)
        self.assertEqual(parse_single("mysql", A2_SQL), A2_TREE)
        self.assertEqual(parse_single("mysql", A3_SQL), A3_TREE)
        self.assertEqual(parse_single("sqlserver", B_SQL), B_TREE)


class TestFrozenDelimiterIsAlsoSubject(unittest.TestCase):
    """The frozen parse's own parse_delimiters is a co-subject: characterize
    its comment-blind behavior so the chain's own framer is the tested fix."""

    def test_frozen_splitter_is_fooled_by_in_comment_switch(self):
        from mo_sql_parsing import parse_delimiters

        frozen = list(parse_delimiters(A_FULL))
        self.assertIn("/* 甲卷跨行注释开始", frozen)  # comment cut open at fake line
        self.assertTrue(any(segment.strip() == "DELIMITER ;" for segment in frozen))
        # The frozen whole-reel pipeline then chokes on the unclosed comment;
        # mo_parsing renders the Chinese fragment as \\uXXXX escapes.
        from mo_sql_parsing import parse_mysql

        with self.assertRaises(Exception) as caught:
            parse_mysql(A_FULL)
        escaped_marker = "".join(f"\\u{ord(ch):04x}" for ch in "甲卷跨行注释")
        self.assertIn(escaped_marker, str(caught.exception))

        # The chain framer over the identical reel text yields the strict
        # canonical manifest (already asserted by TestCanonicalTwoReelDelivery).
        driver = run_canonical()
        verify_canonical(driver)

    def test_frozen_splitter_default_semicolon_is_grammar_native(self):
        # parse_delimiters(ignore=";") leaves the default semicolon stream as
        # one block; the grammar itself separates the two statements and the
        # public entry returns two trees.
        from mo_sql_parsing import parse, parse_delimiters

        plain = "SELECT 1 AS a;\nSELECT 2 AS b;\n"
        self.assertEqual(list(parse_delimiters(plain)), [plain.strip()])
        self.assertEqual(
            parse("SELECT 1 AS a; SELECT 2 AS b"),
            [
                {"select": {"name": "a", "value": 1}},
                {"select": {"name": "b", "value": 2}},
            ],
        )

    def test_frozen_splitter_splits_custom_delimiter_after_switch(self):
        from mo_sql_parsing import parse_delimiters

        script = "DELIMITER $$\nSELECT 1 AS a\n$$\nSELECT 2 AS b\n$$\n"
        segments = list(parse_delimiters(script))
        self.assertEqual(segments[0], "DELIMITER $$")
        self.assertEqual(segments[1].strip(), "SELECT 1 AS a")
        self.assertEqual(segments[2].strip(), "SELECT 2 AS b")
        self.assertEqual(segments[-1], "")


class TestRegressionTeeth(unittest.TestCase):
    """The scripted checks must fail against the two plausible local-sample
    cheating implementations."""

    def test_shared_delimiter_across_reels_fails_pause_checkpoint(self):
        driver = run_to_pause(hub_factory=_SharedDelimiterHub)

        # Demonstrate the bug actually manifests: B has not been booked during
        # A's $$ pause because the shared cell was switched to $$ for A.
        b_records = driver.hub.channels["B"].records
        self.assertEqual([r.kind for r in b_records], [])
        self.assertEqual(driver.hub.channels["B"].delimiter, "$$")

        with self.assertRaises(AssertionError):
            verify_pause_checkpoint(driver)

    def test_last_chunk_only_restart_fails_recovery(self):
        driver = run_restart_scenario(driver_cls=_LastChunkRestartDriver)

        # The buggy recovery lost A's pre-crash prefix: A2 is never re-framed.
        a_keys = [r.key for r in driver.receipts if r.channel == "A"]
        self.assertNotIn(A2_SQL, a_keys)
        new_a_queries = [
            r.key for r in driver.hub.channels["A"].records if r.kind == "query"
        ]
        self.assertNotIn(A2_SQL, new_a_queries)

        with self.assertRaises(AssertionError):
            verify_restart_recovery(driver)

    def test_correct_implementations_pass_all_checks(self):
        verify_canonical(run_canonical())
        verify_pause_checkpoint(run_to_pause())
        verify_restart_recovery(run_restart_scenario())


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
