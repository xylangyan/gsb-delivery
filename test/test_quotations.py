"""Tests for approval-gated pre-quotation of label pairs (:mod:`graphtage.quotations`)."""

from unittest import TestCase
from unittest.mock import patch

from graphtage import batch_distance
from graphtage.batch_distance import all_flat, all_pairs
from graphtage.levenshtein import levenshtein_distance
from graphtage.quotations import (
    ACTIVE,
    ApprovalSnapshot,
    DeferredQuote,
    InapplicableRequest,
    PendingReview,
    QuotationConflict,
    QuotationFailure,
    QuotationLedger,
    QuotationReceipt,
    QuotationRequest,
)


def request(request_id: str, left: str | bytes, right: str | bytes) -> QuotationRequest:
    """Builds an application whose original ids derive from its request id."""
    return QuotationRequest(request_id, f"old-{request_id}", f"new-{request_id}", left, right)


class TestQuotationDesk(TestCase):
    def setUp(self):
        self.ledger = QuotationLedger()
        self.first = request("app-1", "箱", "箱号")
        self.second = request("app-2", "北站", "西站")
        self.repeated = request("app-3", "箱", "箱号")

    def test_identical_pairs_share_one_quote_but_each_application_gets_a_receipt(self):
        """Two distinct pairs open two quotes; the repeated pair reuses the first quote and gets its own receipt.

        The native batch distance entry point runs once over the two distinct pairs, while all three applications
        leave receipts recording their own original ids. Nothing is computed for any cartesian pair nobody asked
        for.

        """
        applications = [self.first, self.second, self.repeated]
        with patch("graphtage.quotations.all_flat", wraps=all_flat) as native:
            result = self.ledger.quote_batch(applications, approvals=list(applications))
        self.assertEqual(3, len(result.receipts))
        self.assertEqual(1, native.call_count)
        batched_left, batched_right = native.call_args.args
        self.assertEqual(sorted(zip(batched_left, batched_right, strict=True)), [("北站", "西站"), ("箱", "箱号")])
        for receipt in result.receipts:
            self.assertEqual(1, receipt.distance)
        first_receipt = self.ledger.receipt("app-1")
        repeated_receipt = self.ledger.receipt("app-3")
        self.assertEqual(first_receipt.quote_id, repeated_receipt.quote_id)
        self.assertNotEqual(first_receipt.quote_id, self.ledger.receipt("app-2").quote_id)
        self.assertEqual(("old-app-1", "new-app-1"), (first_receipt.left_id, first_receipt.right_id))
        self.assertEqual(("old-app-3", "new-app-3"), (repeated_receipt.left_id, repeated_receipt.right_id))
        self.assertEqual(2, self.ledger.active_quote_count)
        self.assertEqual(2, len(self.ledger.quotes()))
        self.assertIsNone(self.ledger.quote_for("箱", "西站"))
        self.assertIsNone(self.ledger.quote_for("北站", "箱号"))

    def test_an_unapproved_pair_stays_pending_even_when_its_strings_appeared_elsewhere(self):
        """Seeing both strings in other approved pairs never approves the cross pair itself."""
        self.ledger.quote_batch([self.first, self.second], approvals=[self.first, self.second])
        cross = request("app-4", "箱", "西站")
        pending = self.ledger.request_review(cross)
        self.assertIsInstance(pending, PendingReview)
        self.assertEqual(1, len(self.ledger.pending_reviews()))
        self.assertIsNone(self.ledger.quote_for("箱", "西站"))
        result = self.ledger.quote_batch([cross])
        self.assertEqual((), result.receipts)
        self.assertEqual(1, len(result.pending))
        self.assertEqual(2, self.ledger.active_quote_count)
        with self.assertRaises(KeyError):
            self.ledger.receipt("app-4")

    def test_bytes_pair_is_its_own_quote_and_a_mixed_pair_is_inapplicable(self):
        """The UTF-8 byte spelling is a different pair priced at 3; a str/bytes mix is declined alone.

        The quotes already checked against the text spellings stay in place.

        """
        text_pair = request("text", "箱", "箱号")
        byte_pair = request("bytes", "箱".encode(), "箱号".encode())
        mixed_pair = request("mixed", "箱", "箱号".encode())
        result = self.ledger.quote_batch(
            [text_pair, byte_pair, mixed_pair], approvals=[text_pair, byte_pair, mixed_pair]
        )
        self.assertEqual(2, len(result.receipts))
        self.assertEqual(1, self.ledger.receipt("text").distance)
        self.assertEqual(3, self.ledger.receipt("bytes").distance)
        self.assertEqual(1, len(result.inapplicable))
        self.assertIsInstance(result.inapplicable[0], InapplicableRequest)
        self.assertEqual(1, len(self.ledger.inapplicable_requests()))
        self.assertEqual(2, self.ledger.active_quote_count)
        self.assertIsNone(self.ledger.quote_for("箱", "箱号".encode()))
        self.assertEqual(3, self.ledger.quote_for("箱".encode(), "箱号".encode()).distance)
        self.assertEqual(1, self.ledger.quote_for("箱", "箱号").distance)

    def test_a_second_handoff_appends_approvals_and_keeps_earlier_records_queryable(self):
        """A later batch adds pairs without disturbing the receipts and table already issued."""
        first = self.ledger.quote_batch([self.first], approvals=[self.first])
        second = self.ledger.quote_batch([self.second], approvals=[self.second])
        self.assertEqual((1, 2), self.ledger.batch_ids())
        self.assertEqual(first.batch_id, self.ledger.batch(1).batch_id)
        self.assertEqual(1, self.ledger.batch(1).receipts[0].distance)
        self.assertEqual(1, self.ledger.batch(2).receipts[0].distance)
        self.assertEqual(2, self.ledger.active_quote_count)
        self.assertEqual(1, len(self.ledger.receipt_issues("app-1")))


class TestQuoteLimit(TestCase):
    def setUp(self):
        self.ledger = QuotationLedger(quote_limit=3)

    def test_a_new_pair_is_deferred_rather_than_evicting_an_in_force_quote(self):
        """The cap reserves cells for registered valid pairs; the fourth pair waits and nothing is displaced."""
        first_batch = [request(f"a{i}", f"左{i}", f"右{i}") for i in range(3)]
        self.ledger.quote_batch(first_batch, approvals=list(first_batch))
        self.assertEqual(3, self.ledger.active_quote_count)
        original_quotes = {quote.quote_id: quote for quote in self.ledger.quotes()}
        extra = request("a3", "全新", "全新品")
        result = self.ledger.quote_batch([extra], approvals=[extra])
        self.assertEqual((), result.receipts)
        self.assertEqual(1, len(result.deferred))
        self.assertIsInstance(result.deferred[0], DeferredQuote)
        self.assertEqual(3, self.ledger.active_quote_count)
        for quote in self.ledger.quotes():
            self.assertEqual(ACTIVE, quote.status)
            self.assertEqual(original_quotes[quote.quote_id].distance, quote.distance)

    def test_expiry_frees_a_slot_and_a_later_approval_reuses_the_signed_result(self):
        """Expiry releases the pair; approving it again while a slot is free re-signs the held distance."""
        kept = request("keep", "甲", "甲乙")
        lapsed = request("lapse", "丙", "丙丁")
        filler = request("fill0", "辰0", "巳0")
        self.ledger.quote_batch([kept, lapsed, filler], approvals=[kept, lapsed, filler])
        old_quote = self.ledger.quote_for("丙", "丙丁")
        self.ledger.expire(["lapse"])
        self.assertEqual(2, self.ledger.active_quote_count)
        self.assertIsNone(self.ledger.quote_for("丙", "丙丁"))
        self.assertEqual(1, self.ledger.receipt("lapse").distance)
        with patch("graphtage.quotations.all_flat") as native:
            renewed = self.ledger.quote_batch([lapsed], approvals=[lapsed])
        native.assert_not_called()
        self.assertEqual(1, len(renewed.receipts))
        signed = self.ledger.quote_for("丙", "丙丁")
        self.assertEqual(old_quote.distance, signed.distance)
        self.assertEqual(old_quote.quote_id, signed.reused_from)
        self.assertEqual(3, self.ledger.active_quote_count)
        # With every cell taken again, a brand-new pair waits rather than displacing a valid quote.
        extra = request("extra", "全新", "全新品")
        deferred = self.ledger.quote_batch([extra], approvals=[extra])
        self.assertEqual(1, len(deferred.deferred))
        self.assertEqual(3, self.ledger.active_quote_count)
        self.ledger.expire(["keep"])
        retry = self.ledger.retry_deferred()
        self.assertEqual(1, len(retry.receipts))
        self.assertEqual(3, self.ledger.active_quote_count)
        self.assertEqual(1, self.ledger.receipt("lapse").distance)


class TestVersionsAndHandoffs(TestCase):
    def setUp(self):
        self.ledger = QuotationLedger()

    def test_snapshots_keep_their_credentials_when_a_newer_version_loads(self):
        """The table prepared under one version is untouched by a revocation carried by the next version."""
        old_application = request("old-1", "箱", "箱号")
        first = self.ledger.apply_approvals([old_application], version=1)
        self.ledger.quote_batch([old_application])
        # The next handoff withdraws the old request's permission but keeps a literally identical new application.
        replacement = request("new-1", "箱", "箱号")
        second = self.ledger.apply_approvals([replacement], revocations=["old-1"], version=2)
        self.assertEqual(1, first.version)
        self.assertIn(old_application.request_id, first.approved_requests)
        self.assertNotIn("old-1", first.request_status)
        self.assertIn("new-1", second.approved_requests)
        self.assertEqual("revoked", second.request_status["old-1"])
        # The identical new application keeps the pair's quote alive while the old id lapses.
        self.assertEqual(1, self.ledger.active_quote_count)
        with self.assertRaises(TypeError):
            first.approved_requests["anything"] = None  # type: ignore[index]
        with self.assertRaises(TypeError):
            second.request_status["anything"] = None  # type: ignore[index]
        historical = self.ledger.batch(1)
        self.assertEqual("old-1", historical.receipts[0].request_id)
        self.assertEqual((1, 2), self.ledger.versions())

    def test_out_of_order_versions_are_accepted_but_numbers_cannot_be_reused(self):
        """Two approvals arriving out of order both become provable; a reused version number is refused."""
        later = self.ledger.apply_approvals([request("late", "a", "ab")], version=10)
        earlier = self.ledger.apply_approvals([request("early", "c", "cd")], version=5)
        self.assertEqual(10, later.version)
        self.assertEqual(5, earlier.version)
        self.assertEqual((5, 10), self.ledger.versions())
        with self.assertRaises(ValueError):
            self.ledger.apply_approvals([request("again", "e", "ef")], version=5)

    def test_revoking_an_unknown_id_is_an_error(self):
        with self.assertRaises(ValueError):
            self.ledger.apply_approvals(revocations=["never-existed"])

    def test_snapshots_are_immutable_views(self):
        snapshot = self.ledger.apply_approvals([request("one", "a", "b")])
        self.assertIsInstance(snapshot, ApprovalSnapshot)
        with self.assertRaises(TypeError):
            snapshot.receipts["x"] = None  # type: ignore[index]


class TestFailures(TestCase):
    def test_one_failed_pair_is_acknowledged_but_never_occupies_a_slot_or_the_formal_table(self):
        """Other applications in the batch are priced; the failure stays on record outside the receipt table."""
        ledger = QuotationLedger(quote_limit=2)
        broken = request("broken", "坏", "坏了")
        healthy = request("healthy", "好", "好了")
        real_distance = levenshtein_distance

        def scalar(left, right):
            if left == "坏":
                raise RuntimeError("scalar distance failed")
            return real_distance(left, right)

        with (
            patch("graphtage.quotations.all_flat", side_effect=RuntimeError("batch distance failed")),
            patch("graphtage.quotations.levenshtein_distance", side_effect=scalar),
        ):
            result = ledger.quote_batch([broken, healthy], approvals=[broken, healthy])
        self.assertEqual(1, len(result.receipts))
        self.assertEqual("healthy", result.receipts[0].request_id)
        self.assertEqual(1, len(result.failures))
        self.assertIsInstance(result.failures[0], QuotationFailure)
        self.assertEqual(1, ledger.active_quote_count)
        self.assertIsNone(ledger.quote_for("坏", "坏了"))
        self.assertEqual(1, ledger.receipt("healthy").distance)
        # The historical table keeps both categories, and the failure never became a receipt there either.
        historical = ledger.batch(1)
        self.assertEqual(1, len(historical.receipts))
        self.assertEqual(1, len(historical.failures))

    def test_a_revoked_failure_is_not_retried_but_signed_history_stays_queryable(self):
        """Retry re-reads current permissions: the withdrawn failure drops out; earlier receipts survive."""
        ledger = QuotationLedger()
        broken = request("broken", "坏", "坏了")
        healthy = request("healthy", "好", "好了")
        real_distance = levenshtein_distance

        def scalar(left, right):
            if left == "坏":
                raise RuntimeError("scalar distance failed")
            return real_distance(left, right)

        with (
            patch("graphtage.quotations.all_flat", side_effect=RuntimeError("batch distance failed")),
            patch("graphtage.quotations.levenshtein_distance", side_effect=scalar),
        ):
            first = ledger.quote_batch([broken, healthy], approvals=[broken, healthy])
            retry = ledger.retry_failures()
        self.assertEqual(1, len(first.failures))
        self.assertEqual(1, len(retry.failures))
        self.assertEqual(2, retry.batch_id)
        ledger.apply_approvals(revocations=["broken"])
        dropped = ledger.retry_failures()
        self.assertEqual((), dropped.receipts)
        self.assertEqual((), dropped.failures)
        self.assertEqual((), ledger.failures())
        self.assertEqual(1, ledger.active_quote_count)
        self.assertEqual(1, ledger.batch(1).receipts[0].distance)
        # Once the permission is signed again and the computation works, the pair prices normally.
        repaired = ledger.quote_batch([broken], approvals=[broken])
        self.assertEqual(1, len(repaired.receipts))
        self.assertEqual(1, ledger.receipt("broken").distance)
        self.assertEqual(2, ledger.active_quote_count)


class TestConflictsAndResends(TestCase):
    def setUp(self):
        self.ledger = QuotationLedger()
        self.application = request("r-1", "箱", "箱号")
        self.ledger.quote_batch([self.application], approvals=[self.application])

    def test_the_same_id_with_the_same_originals_deduplicates_to_one_receipt(self):
        """A resend answers with the signed receipt and opens no new quote."""
        with patch("graphtage.quotations.all_flat") as native:
            result = self.ledger.quote_batch([self.application])
        native.assert_not_called()
        self.assertEqual(1, len(result.receipts))
        self.assertIs(result.receipts[0], self.ledger.receipt("r-1"))
        self.assertEqual(1, len(self.ledger.receipt_issues("r-1")))
        self.assertEqual(1, self.ledger.active_quote_count)

    def test_the_same_id_with_different_originals_is_a_conflict_and_changes_nothing(self):
        """The later, changed application is refused and never fabricates an unapproved pair."""
        changed = QuotationRequest("r-1", "old-r-1", "new-r-1", "箱", "箱子")
        result = self.ledger.quote_batch([changed])
        self.assertEqual(1, len(result.conflicts))
        conflict = result.conflicts[0]
        self.assertIsInstance(conflict, QuotationConflict)
        self.assertEqual(("箱", "箱号"), (conflict.existing.left, conflict.existing.right))
        self.assertEqual(1, len(self.ledger.conflicts()))
        self.assertEqual(("箱", "箱号"), (self.ledger.request("r-1").left, self.ledger.request("r-1").right))
        self.assertIsNone(self.ledger.quote_for("箱", "箱子"))
        self.assertEqual(1, self.ledger.receipt("r-1").distance)

    def test_two_unordered_approvals_plus_one_resend_all_remain_provable(self):
        """Later changes cannot conjure a pair that was never approved."""
        ledger = QuotationLedger()
        first = request("o-1", "东", "东站")
        second = request("o-2", "南", "南站")
        ledger.apply_approvals([first], version=20)
        ledger.apply_approvals([second], version=2)
        first_batch = ledger.quote_batch([first])
        second_batch = ledger.quote_batch([second, first])
        self.assertEqual(1, first_batch.receipts[0].distance)
        self.assertEqual(2, len(second_batch.receipts))
        self.assertIs(ledger.receipt_issues("o-1")[0], first_batch.receipts[0])
        self.assertEqual(2, ledger.active_quote_count)
        self.assertIsNone(ledger.quote_for("东", "南站"))


class TestSlotAccounting(TestCase):
    def test_saved_cells_match_the_distinct_valid_pairs_and_the_native_batch_source(self):
        """Cells are counted from registered distinct valid pairs only, using short-strip originals.

        Repeats, pending applications, and mixed-type applications open no cell, and the single native batch call
        carries exactly the fresh distinct pairs. A later batch made entirely of repeats makes no native call.

        """
        ledger = QuotationLedger(quote_limit=10)
        approved = [
            request("p1", "a", "ab"),
            request("p2", "a", "ac"),
            request("p3", "b", "bc"),
            request("p4", "a", "ab"),  # literal repeat of p1 under a different request id
            request("p5", "x", "xy"),
        ]
        unapproved = request("p6", "a", "xy")
        mixed = request("p7", "a", b"ab")
        with patch("graphtage.quotations.all_flat", wraps=all_flat) as native:
            result = ledger.quote_batch([*approved, unapproved, mixed], approvals=[*approved, mixed])
        self.assertEqual(4, ledger.active_quote_count)
        self.assertEqual(4, len(ledger.quotes()))
        self.assertEqual(1, native.call_count)
        batched = sorted(zip(native.call_args.args[0], native.call_args.args[1], strict=True))
        self.assertEqual(
            batched,
            sorted([("a", "ab"), ("a", "ac"), ("b", "bc"), ("x", "xy")]),
        )
        self.assertEqual(5, len(result.receipts))
        self.assertEqual(1, len(result.pending))
        self.assertEqual(1, len(result.inapplicable))
        for quote in ledger.quotes():
            self.assertEqual(
                levenshtein_distance(quote.left, quote.right),
                quote.distance,
            )
        # A second batch of repeats and the still-unapproved cross pair opens nothing and computes nothing.
        with patch("graphtage.quotations.all_flat") as native:
            again = ledger.quote_batch([approved[0], approved[3], unapproved])
        native.assert_not_called()
        self.assertEqual(2, len(again.receipts))
        self.assertEqual(1, len(again.pending))
        self.assertEqual(4, ledger.active_quote_count)

    def test_revoking_one_holder_frees_nothing_while_another_request_holds_the_same_pair(self):
        """Two applications share one pair; the quote survives the first withdrawal and frees only on the last."""
        ledger = QuotationLedger()
        first = QuotationRequest("h1", "left-1", "right-1", "甲", "甲乙")
        second = QuotationRequest("h2", "left-2", "right-2", "甲", "甲乙")
        ledger.quote_batch([first, second], approvals=[first, second])
        quote = ledger.quote_for("甲", "甲乙")
        self.assertEqual(("h1", "h2"), quote.request_ids)
        ledger.apply_approvals(revocations=["h1"])
        self.assertEqual(ACTIVE, ledger.quote_for("甲", "甲乙").status)
        self.assertEqual(("h2",), ledger.quote_for("甲", "甲乙").request_ids)
        self.assertEqual(1, ledger.active_quote_count)
        ledger.apply_approvals(revocations=["h2"])
        self.assertIsNone(ledger.quote_for("甲", "甲乙"))
        self.assertEqual(0, ledger.active_quote_count)
        # Both receipts stay queryable after the pair leaves the desk.
        self.assertEqual(1, ledger.receipt("h1").distance)
        self.assertEqual(1, ledger.receipt("h2").distance)

    def test_a_pending_application_is_priced_once_its_pair_is_approved(self):
        """Approval after the fact moves an application out of review without pricing anything early."""
        ledger = QuotationLedger()
        late = request("late", "子", "子丑")
        ledger.request_review(late)
        first = ledger.quote_batch([late])
        self.assertEqual((), first.receipts)
        with patch("graphtage.quotations.all_flat") as native:
            ledger.quote_batch([late])
        native.assert_not_called()
        priced = ledger.quote_batch([late], approvals=[late])
        self.assertEqual(1, len(priced.receipts))
        self.assertEqual(1, ledger.receipt("late").distance)
        self.assertEqual((), ledger.pending_reviews())


class TestNativeEntryPoints(TestCase):
    def test_the_ordinary_batch_and_scalar_entry_points_keep_their_own_answers(self):
        """The quotation desk adds a gate; the general-purpose distance APIs behave exactly as before."""
        grid = all_pairs(["箱", "北站"], ["箱号", "西站"])
        self.assertEqual([[1, 2], [2, 1]], grid.tolist())
        self.assertEqual(3, levenshtein_distance("箱".encode(), "箱号".encode()))
        self.assertEqual(
            [1, 1],
            all_flat(["箱", "北站"], ["箱号", "西站"]).tolist(),
        )
        self.assertEqual(3, batch_distance.cost("kitten", "sitting"))


class TestConcurrency(TestCase):
    def test_approvals_and_batches_interleaving_on_two_threads_stay_consistent(self):
        """Approval arrivals are not synchronized with pricing; concurrent use never corrupts the ledger."""
        import threading

        ledger = QuotationLedger(quote_limit=4)
        errors: list[Exception] = []

        def approve():
            for index in range(30):
                try:
                    ledger.apply_approvals([request(f"a{index}", f"甲{index}", f"乙{index}")])
                except Exception as error:
                    errors.append(error)

        def price():
            for index in range(30):
                try:
                    ledger.quote_batch(
                        [
                            request(f"a{index}", f"甲{index}", f"乙{index}"),
                            request(f"b{index}", f"丙{index}", f"丁{index}"),
                        ]
                    )
                except Exception as error:
                    errors.append(error)

        threads = [threading.Thread(target=approve), threading.Thread(target=price)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([], errors)
        self.assertLessEqual(ledger.active_quote_count, 4)
        for quote in ledger.quotes():
            self.assertEqual(ACTIVE, quote.status)
            self.assertEqual(
                levenshtein_distance(quote.left, quote.right),
                ledger.receipt(next(iter(quote.request_ids))).distance,
            )
