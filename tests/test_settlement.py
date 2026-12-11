"""Tests for the settlement migration domain."""

from __future__ import annotations

import gc
import tracemalloc
from decimal import Decimal

import pytest

from settlement import (
    Amount,
    AmountError,
    AmountNotExactInCents,
    AmountState,
    Authorization,
    Batch,
    LegacyDisplayStatus,
    SettlementStore,
    open_download,
    publish_and_download,
)
from settlement.batch import BatchState
from settlement.flow import Publisher
from settlement.money import sum_amounts


def canonical_lines():
    return [
        ("甲", Decimal("0.005")),
        ("乙", Decimal("0.005")),
        ("丙", Decimal("0.020")),
        ("丁", Decimal("-0.010")),
    ]


def canonical_batch(batch_id="B1", groups=()):
    return Batch.from_values(
        batch_id,
        canonical_lines(),
        official_total=Decimal("0.020"),
        authorized_groups=groups,
    )


class TestAmountStates:
    def test_integer_zero_and_decimal_zero_are_distinct(self):
        integer_zero = Amount.from_row(0)
        decimal_zero = Amount.from_row(Decimal("0.000"))

        assert integer_zero.state is AmountState.INTEGER_ZERO
        assert decimal_zero.state is AmountState.DECIMAL_ZERO
        assert integer_zero.text == "0"
        assert decimal_zero.text == "0.000"
        assert integer_zero.scale == 0
        assert decimal_zero.scale == 3
        assert integer_zero != decimal_zero

    def test_sql_null_and_missing_column_are_distinct(self):
        sql_null = Amount.from_row(None)
        missing = Amount.from_row(None, column_present=False)

        assert sql_null.state is AmountState.SQL_NULL
        assert missing.state is AmountState.MISSING_COLUMN
        assert sql_null.present is False
        assert missing.present is False
        assert sql_null != missing
        assert sql_null.to_dict() == {
            "value": None,
            "state": "sql_null",
            "raw": None,
        }
        assert missing.to_dict()["state"] == "missing_column"

    def test_absent_amounts_never_become_zero(self):
        assert Amount.sql_null().exact_cents() is None
        assert Amount.missing_column().exact_cents() is None
        assert sum_amounts([Amount.from_int(1), Amount.sql_null()]) is None
        with pytest.raises(AmountError):
            Amount.sql_null().as_decimal()

    def test_trailing_zeroes_and_sign_are_preserved(self):
        a = Amount.from_decimal("0.020")
        b = Amount.from_decimal("-0.010")
        assert a.text == "0.020"
        assert a.scale == 3
        assert b.text == "-0.010"
        assert b.sign == -1

    def test_cent_exactness_rejects_sub_cent(self):
        assert Amount.from_decimal("0.005").exact_cents() is None
        assert Amount.from_decimal("0.020").exact_cents() == 2
        assert Amount.from_decimal("-0.010").exact_cents() == -1
        with pytest.raises(AmountNotExactInCents):
            Amount.from_decimal("0.005").require_exact_cents()


class TestBatchTotals:
    def test_official_total_equals_all_four_exact_lines(self):
        batch = canonical_batch()
        assert batch.assert_official_total() == Decimal("0.020")
        assert batch.state() is BatchState.COMPLETE

    def test_wrong_official_total_is_rejected(self):
        batch = Batch.from_values(
            "bad",
            canonical_lines(),
            official_total=Decimal("0.021"),
        )
        with pytest.raises(AmountError):
            batch.assert_official_total()

    def test_store_refuses_to_publish_wrong_total(self):
        with SettlementStore() as store:
            batch = Batch.from_values(
                "bad",
                canonical_lines(),
                official_total=Decimal("0.021"),
            )
            with pytest.raises(AmountError):
                store.publish(batch)


class TestLegacyView:
    def test_without_authorization_005_lines_stay_pending(self):
        view = canonical_batch().legacy_view()

        by_key = {line.key: line for line in view.lines}
        assert by_key["丙"].cents == 2
        assert by_key["丁"].cents == -1
        assert by_key["甲"].cents is None
        assert by_key["乙"].cents is None
        assert by_key["甲"].status is LegacyDisplayStatus.PENDING
        assert "not an exact number of cents" in by_key["甲"].reason
        assert view.complete is False
        assert "甲" in view.complete_reason and "乙" in view.complete_reason
        assert view.cents == 1

    def test_group_authorization_delivers_one_cent_not_two(self):
        base = canonical_batch()
        group = Authorization.for_group("G1", [base.line("甲"), base.line("乙")], 1)
        batch = canonical_batch(groups=(group,))
        view = batch.legacy_view()

        assert view.receipts == (view.receipts[0],)
        receipt = view.receipts[0]
        assert receipt.cents == 1
        assert receipt.original_keys == ("甲", "乙")
        # 丙 +2, 丁 -1, plus the single grouped cent.
        assert view.cents == 2
        assert view.complete is True

        by_key = {line.key: line for line in view.lines}
        assert by_key["甲"].status is LegacyDisplayStatus.GROUPED
        assert by_key["乙"].status is LegacyDisplayStatus.GROUPED
        assert by_key["甲"].cents is None
        assert by_key["乙"].cents is None
        assert by_key["丙"].cents == 2
        assert by_key["丁"].cents == -1

    def test_new_interface_keeps_original_values(self):
        base = canonical_batch()
        group = Authorization.for_group("G1", [base.line("甲"), base.line("乙")], 1)
        batch = canonical_batch(groups=(group,))
        new = {line["key"]: line for line in batch.new_view()}

        assert new["甲"]["amount"]["value"] == "0.005"
        assert new["乙"]["amount"]["value"] == "0.005"
        assert new["甲"]["scale"] == 3
        assert new["乙"]["scale"] == 3
        assert new["丙"]["amount"]["value"] == "0.020"
        assert new["丁"]["amount"]["value"] == "-0.010"

    def test_unsupported_group_authorization_is_rejected(self):
        base = canonical_batch()
        group = Authorization.for_group("G1", [base.line("甲"), base.line("乙")], 2)
        batch = canonical_batch(groups=(group,))
        with pytest.raises(ValueError, match="group rounds to 1"):
            batch.legacy_view()


class TestStorePages:
    def test_credential_pins_version_and_pages(self):
        with SettlementStore() as store:
            first = store.publish(canonical_batch("B1"))
            credential = store.issue_download("B1")

            assert first.version == 1
            assert credential.version == 1
            page = store.page(credential.credential_id, 1, page_size=2)
            assert page.version == 1
            assert [line["key"] for line in page.lines] == ["甲", "乙"]
            assert page.has_next is True

            # Publishing a newer snapshot must not move the old credential.
            store.publish(canonical_batch("B1"))
            assert store.reopen_download(credential.credential_id).version == 1
            page2 = store.page(credential.credential_id, 2, page_size=2)
            assert page2.version == 1
            assert [line["key"] for line in page2.lines] == ["丙", "丁"]

    def test_every_page_and_total_share_one_version(self):
        with SettlementStore() as store:
            store.publish(canonical_batch("B1"))
            credential = store.issue_download("B1")
            store.publish(canonical_batch("B1"))

            pages = list(store.iter_pages(credential.credential_id, page_size=3))
            assert [page.version for page in pages] == [1, 1]
            assert all(
                line["amount"]["value"] != "9.999"
                for page in pages
                for line in page.lines
            )
            info = store.reopen_download(credential.credential_id)
            assert info.version == 1
            assert info.total.text == "0.020"

    def test_authorization_is_not_converted_twice(self):
        base = canonical_batch()
        group = Authorization.for_group("G1", [base.line("甲"), base.line("乙")], 1)
        batch = canonical_batch(groups=(group,))
        with SettlementStore() as store:
            store.publish(batch)
            credential = store.issue_download(batch.batch_id)

            first = store.legacy_view(credential.credential_id)
            second = store.legacy_view(credential.credential_id)
            assert first.cents == 2
            assert second.cents == 2
            assert store.legacy_receipts(credential.credential_id) == [
                r for r in first.receipts
            ]


class TestRecovery:
    def test_interrupted_read_recovers_same_credential(self):
        base = canonical_batch()
        group = Authorization.for_group("G1", [base.line("甲"), base.line("乙")], 1)
        batch = canonical_batch(groups=(group,))
        with SettlementStore() as store:
            publisher = Publisher(store, batch, credential_id="HIST-1")
            publisher.publish()

            # Simulate: old interface delivered page 1, new interface got the
            # header, then the process stopped before page 2.
            page1 = store.page("HIST-1", 1, page_size=2)
            assert page1.version == 1
            assert store.credential_info("HIST-1").total.text == "0.020"

            # A second, unrelated batch may be published during recovery.
            other = Batch.from_values(
                "B2",
                [("戊", Decimal("1.000"))],
                official_total=Decimal("1.000"),
            )
            store.publish(other)

            resumed = publisher.recover()
            assert resumed.version == 1
            pages = list(store.iter_pages("HIST-1", page_size=2))
            assert {page.version for page in pages} == {1}
            view = store.legacy_view("HIST-1")
            assert view.cents == 2
            assert store.legacy_receipts("HIST-1")[0].cents == 1

    def test_failed_publication_can_be_completed_later(self):
        with SettlementStore() as store:
            publisher = Publisher(store, canonical_batch("B1"), "HIST-2")
            # Simulate a crash before the snapshot exists.
            assert publisher.recover().version == 1
            assert publisher.recover().version == 1

    def test_other_batch_can_continue(self):
        with SettlementStore() as store:
            store.publish(canonical_batch("B1"))
            credential = store.issue_download("B1")
            other = Batch.from_values(
                "B2",
                [("戊", Decimal("1.000"))],
                official_total=Decimal("1.000"),
            )
            publication = store.publish(other)
            assert publication.version == 1
            assert store.credential_info(credential.credential_id).version == 1


class TestLargeHandoff:
    def test_hundred_thousand_lines_stream_and_audit(self):
        count = 100_000
        lines = ((f"L{i:06d}", Decimal("0.005")) for i in range(count))
        batch = Batch.from_values(
            "BIG",
            lines,
            official_total=Decimal("500.000"),
        )
        with SettlementStore() as store:
            store.publish(batch)
            credential = store.issue_download("BIG")
            audit = store.audit("BIG")
            assert audit.line_count == count
            assert audit.total_matches is True
            assert audit.signed_total == Decimal("500.000")

            # Iterating pages does not keep the whole batch in memory.
            gc.collect()
            tracemalloc.start()
            try:
                baseline = tracemalloc.get_traced_memory()[0]
                seen = 0
                for page in store.iter_pages(credential.credential_id, page_size=5000):
                    seen += len(page.lines)
                    assert page.version == 1
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert seen == count
            # A single 5,000-line page is roughly a few hundred KiB; the
            # whole 100,000-line batch must never be retained.
            assert peak - baseline < 32 * 1024 * 1024

    def test_absent_states_survive_storage_and_audit(self):
        batch = Batch.from_values(
            "STATES",
            [
                ("integer", Amount.from_row(0)),
                ("decimal", Amount.from_row(Decimal("0.000"))),
                ("sql_null", Amount.from_row(None)),
                ("missing", Amount.from_row(None, column_present=False)),
            ],
            official_total=Decimal("0"),
        )
        with SettlementStore() as store:
            store.publish(batch)
            credential = store.issue_download("STATES")
            lines = {
                line["key"]: line
                for line in store.read_all(credential.credential_id, page_size=2)
            }
            assert lines["integer"]["amount"]["state"] == "integer_zero"
            assert lines["integer"]["scale"] == 0
            assert lines["decimal"]["amount"]["state"] == "decimal_zero"
            assert lines["decimal"]["scale"] == 3
            assert lines["sql_null"]["amount"]["state"] == "sql_null"
            assert lines["missing"]["amount"]["state"] == "missing_column"

            audit = store.audit("STATES")
            assert audit.line_count == 4
            assert audit.computed_total == Decimal("0.000")
            assert audit.total_matches is True

            view = {
                line.key: line
                for line in store.legacy_view(credential.credential_id).lines
            }
            assert view["sql_null"].cents is None
            assert "sql_null" in view["sql_null"].reason
            assert view["missing"].cents is None
            assert "missing_column" in view["missing"].reason

    def test_audit_exposes_signed_part_line_by_line(self):
        batch = Batch.from_values(
            "AUD",
            canonical_lines(),
            official_total=Decimal("0.020"),
            pending={"甲": "waiting for grouped authorization"},
        )
        with SettlementStore() as store:
            store.publish(batch)
            audit = store.audit("AUD")
            assert audit.signed_keys == ("乙", "丙", "丁")
            assert audit.signed_total == Decimal("0.015")
            assert audit.computed_total == Decimal("0.020")
            assert audit.total_matches is True


class TestInterface:
    def test_publish_and_download_helper(self):
        with SettlementStore() as store:
            download = publish_and_download(
                store, canonical_batch("B1"), credential_id="C1"
            )
            assert download.version == 1
            assert download.total.text == "0.020"
            assert open_download(store, "C1").version == 1
