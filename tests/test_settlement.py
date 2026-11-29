# -*- coding: utf-8 -*-
"""Tests for whole-document provisional settlement."""

from . import _unittest as unittest

from datatest.settlement import (
    Allocation,
    Coupon,
    DocumentDifference,
    Issuance,
    ReturnedDocument,
    SettlementBook,
    SettlementPreview,
    SettlementReceipt,
    settle,
)
from datatest import ValidationError
from datatest.differences import Deviation
from datatest.differences import Missing


EAST = 'east'
WEST = 'west'


def diff(document_no, item_no, kind, value=None, warehouse=EAST,
         revision_no='r1'):
    return {
        'warehouse': warehouse,
        'document_no': document_no,
        'revision_no': revision_no,
        'item_no': item_no,
        'kind': kind,
        'value': value,
    }


def coupon_map(preview):
    return sorted(
        (x.document_no, x.item_no, x.coupon_code)
        for x in preview.allocations
    )


class TestNarrativeScenario(unittest.TestCase):
    """Exercise the complete acceptance narrative in order."""

    def setUp(self):
        self.book = SettlementBook()

    def test_full_scenario(self):
        book = self.book

        # Initially only E17 has a measurement deviation.  Q is tried
        # before G, and the user confirms E17 with Q.
        book.import_difference(diff('E17', 'amount', 'deviation', 100))
        first = book.preview()
        self.assertEqual(first.released, ['E17'])
        self.assertEqual(coupon_map(first), [('E17', 'amount', 'Q')])
        receipt = book.confirm(first)
        self.assertEqual(
            [(x.document_no, x.revision_no, x.coupon_code)
             for x in receipt.issuances],
            [('E17', 'r1', 'Q')]
        )

        # Next batch: E18, E19, W02.  E18 has the same deviation value
        # as E17 plus a missing field; E19 and W02 have one missing field
        # each.  E19 uses R, W02 uses G, and E18 is returned whole.
        book.import_differences([
            diff('E18', 'amount', 'deviation', 100),
            diff('E18', 'field', 'missing'),
            diff('E19', 'field', 'missing'),
            diff('W02', 'field', 'missing', warehouse=WEST),
        ])
        second = book.preview(priorities=['E18', 'E19', 'W02'])
        self.assertEqual(sorted(second.released), ['E19', 'W02'])
        self.assertEqual(
            coupon_map(second),
            [
                ('E19', 'field', 'R'),
                ('W02', 'field', 'G'),
            ]
        )
        self.assertEqual([x.document_no for x in second.returned], ['E18'])
        self.assertEqual(
            [(x.item_no, x.kind) for x in second.returned[0].differences],
            [('amount', 'deviation'), ('field', 'missing')]
        )
        self.assertEqual(second.unused_coupons, [])

        # This round is intentionally left unconfirmed.

        # E17 revision r2 has no remaining differences.  Importing it
        # alone must not release the old Q issuance.
        book.import_revision(
            document_no='E17',
            revision_no='r2',
            differences=[],
        )
        after_import = book.preview()
        self.assertIn('E17', after_import.complete_documents)
        self.assertNotIn('E17', after_import.released)
        self.assertEqual(
            [(x.document_no, x.revision_no, x.coupon_code, x.active)
             for x in book.issuances],
            [('E17', 'r1', 'Q', True)]
        )

        # Human withdrawal of the old issuance frees Q, so re-review
        # releases E18 with Q and R, W02 with G, and returns E19.
        withdrawal = book.withdraw(
            document_no='E17',
            revision_no='r1',
            notification_id='withdraw-1',
        )
        self.assertTrue(withdrawal.changed)
        self.assertEqual(len(withdrawal), 1)

        third = book.preview(priorities=['E18', 'E19', 'W02'])
        self.assertEqual(sorted(third.released), ['E18', 'W02'])
        self.assertEqual(
            coupon_map(third),
            [
                ('E18', 'amount', 'Q'),
                ('E18', 'field', 'R'),
                ('W02', 'field', 'G'),
            ]
        )
        self.assertEqual([x.document_no for x in third.returned], ['E19'])
        self.assertEqual(
            [(x.item_no, x.kind) for x in third.returned[0].differences],
            [('field', 'missing')]
        )

        final = book.confirm(third)
        self.assertEqual(
            [(x.document_no, x.coupon_code) for x in final.active_issuances],
            [('E18', 'Q'), ('E18', 'R'), ('W02', 'G')]
        )
        self.assertEqual(
            [(x.document_no, x.revision_no, x.coupon_code)
             for x in final.withdrawals],
            [('E17', 'r1', 'Q')]
        )
        self.assertEqual(
            [(x.document_no, [(d.item_no, d.kind) for d in x.differences])
             for x in final.returned],
            [('E19', [('field', 'missing')])]
        )

        # Receipt queries can identify every actual use and withdrawal.
        matches = final.find_issuance(
            document_no='E18', revision_no='r1', coupon='Q')
        self.assertEqual(len(matches), 1)
        self.assertIsInstance(matches[0], Issuance)
        withdrawn = final.find_withdrawal(
            document_no='E17', revision_no='r1')
        self.assertEqual(len(withdrawn), 1)
        self.assertEqual(withdrawn[0].coupon_code, 'Q')

    def test_repeated_import_and_withdrawal_are_idempotent(self):
        book = self.book
        book.import_difference(diff('E17', 'amount', 'deviation'))
        book.confirm(book.preview())

        book.import_revision('E17', 'r2', [])
        book.import_revision('E17', 'r2', [])

        first = book.withdraw(
            document_no='E17', revision_no='r1',
            notification_id='notice-a',
        )
        second = book.withdraw(
            document_no='E17', revision_no='r1',
            notification_id='notice-a',
        )
        self.assertTrue(first.changed)
        self.assertFalse(second.changed)
        self.assertEqual(len(book.withdrawals), 1)

        # A new notification for an already-withdrawn issuance also
        # changes nothing.
        third = book.withdraw(
            document_no='E17', revision_no='r1',
            notification_id='notice-b',
        )
        self.assertFalse(third.changed)
        self.assertEqual(len(book.withdrawals), 1)

        preview = book.preview()
        book.confirm(preview)
        book.confirm(preview)
        self.assertEqual(len(book.issuances), 1)


class TestAllocationRules(unittest.TestCase):
    def test_maximizes_released_documents_before_priority(self):
        book = SettlementBook()
        book.import_differences([
            diff('E1', 'amount', 'deviation'),
            diff('W1', 'field', 'missing', warehouse=WEST),
            diff('W2', 'field', 'missing', warehouse=WEST),
        ])
        preview = book.preview(priorities=['E1', 'W1', 'W2'])
        self.assertEqual(sorted(preview.released), ['E1', 'W1'])
        self.assertEqual([x.document_no for x in preview.returned], ['W2'])

    def test_priority_breaks_equal_release_count(self):
        book = SettlementBook(coupons=[Coupon('Q')])
        book.import_differences([
            diff('A', 'amount', 'deviation'),
            diff('B', 'amount', 'deviation'),
        ])
        preview = book.preview(priorities=['B', 'A'])
        self.assertEqual(preview.released, ['B'])
        self.assertEqual([x.document_no for x in preview.returned], ['A'])

    def test_coupon_order_selects_equivalent_coupon(self):
        book = SettlementBook(coupons=[Coupon('G'), Coupon('Q')])
        book.import_difference(diff('E', 'amount', 'deviation'))
        self.assertEqual(
            coupon_map(book.preview()), [('E', 'amount', 'G')])

    def test_coupon_order_breaks_equivalent_signatures(self):
        book = SettlementBook()
        book.import_difference(diff('E17', 'amount', 'deviation'))
        preview = book.preview()
        self.assertEqual(coupon_map(preview), [('E17', 'amount', 'Q')])

        reversed_book = SettlementBook(coupon_order=['G', 'Q', 'R'])
        reversed_book.import_difference(diff('E17', 'amount', 'deviation'))
        reversed_preview = reversed_book.preview()
        self.assertEqual(
            coupon_map(reversed_preview), [('E17', 'amount', 'G')])

    def test_whole_document_return_keeps_all_original_differences(self):
        book = SettlementBook()
        # Hold Q on E17 first, mirroring the live batch.
        book.import_difference(diff('E17', 'amount', 'deviation', 100))
        book.confirm(book.preview())
        book.import_differences([
            diff('E18', 'amount', 'deviation', 100),
            diff('E18', 'field', 'missing'),
            diff('E19', 'field2', 'missing'),
            diff('W02', 'field3', 'missing', warehouse=WEST),
        ])
        # E18 cannot be released (needs a deviation plus a missing-field
        # coupon from the East warehouse, and R is the only one).  Even
        # though its deviation matches a coupon, it must not be consumed.
        preview = book.preview(priorities=['E18', 'E19', 'W02'])
        self.assertNotIn('E18', preview.released)
        returned = [x for x in preview.returned if x.document_no == 'E18'][0]
        self.assertEqual(
            [(x.item_no, x.kind) for x in returned.differences],
            [('amount', 'deviation'), ('field', 'missing')]
        )
        self.assertEqual(
            sorted(coupon_map(preview)),
            [('E19', 'field2', 'R'), ('W02', 'field3', 'G')]
        )

    def test_equal_values_in_same_revision_are_separate(self):
        book = SettlementBook()
        # Hold Q on E17 first so E18 has only G and R available.
        book.import_difference(diff('E17', 'amount', 'deviation', 100))
        book.confirm(book.preview())
        book.import_differences([
            diff('E18', 'amount', 'deviation', 100),
            diff('E18', 'amount', 'deviation', 100),
            diff('W02', 'field', 'missing', warehouse=WEST),
        ])
        records = book._documents[(EAST, 'E18')].current_records()
        self.assertEqual(len(records), 2)
        self.assertEqual([x.occurrence for x in records], [0, 1])

        preview = book.preview(priorities=['E18', 'W02'])
        # E18 has two equal deviation values but only one Q is available;
        # it is returned whole with both original differences intact.
        self.assertNotIn('E18', preview.released)
        returned = [x for x in preview.returned
                    if x.document_no == 'E18']
        self.assertEqual(len(returned), 1)
        self.assertEqual(len(returned[0].differences), 2)

    def test_coupon_capacity_is_respected(self):
        book = SettlementBook(coupons=[Coupon('Q')])
        book.import_differences([
            diff('E1', 'amount', 'deviation'),
            diff('E2', 'amount', 'deviation'),
        ])
        preview = book.preview(priorities=['E1', 'E2'])
        self.assertEqual(preview.released, ['E1'])
        self.assertEqual([x.document_no for x in preview.returned], ['E2'])


class TestCouponRules(unittest.TestCase):
    def test_default_coupon_capabilities(self):
        q = Coupon('Q')
        g = Coupon('G')
        r = Coupon('R')

        east_deviation = DocumentDifference(
            warehouse=EAST, document_no='E', item_no='x', kind='deviation')
        east_missing = DocumentDifference(
            warehouse=EAST, document_no='E', item_no='x', kind='missing')
        west_missing = DocumentDifference(
            warehouse=WEST, document_no='W', item_no='x', kind='missing')

        self.assertTrue(q.matches(east_deviation))
        self.assertFalse(q.matches(east_missing))
        self.assertFalse(q.matches(west_missing))

        self.assertTrue(g.matches(east_deviation))
        self.assertFalse(g.matches(east_missing))
        self.assertTrue(g.matches(west_missing))

        self.assertFalse(r.matches(east_deviation))
        self.assertTrue(r.matches(east_missing))
        self.assertFalse(r.matches(west_missing))

    def test_custom_coupon_allowances(self):
        coupon = Coupon('X', allowances=[
            ('east', 'deviation'),
            ('west', 'missing'),
        ])
        self.assertTrue(coupon.matches(DocumentDifference(
            warehouse=EAST, document_no='E', kind='deviation')))
        self.assertTrue(coupon.matches(DocumentDifference(
            warehouse=WEST, document_no='W', kind='missing')))
        self.assertFalse(coupon.matches(DocumentDifference(
            warehouse=EAST, document_no='E', kind='missing')))


class TestPreviewLifecycle(unittest.TestCase):
    def test_preview_does_not_consume_coupons(self):
        book = SettlementBook()
        book.import_difference(diff('E17', 'amount', 'deviation'))
        first = book.preview()
        second = book.preview()
        self.assertFalse(first.confirmed)
        self.assertFalse(second.confirmed)
        self.assertEqual(book.issuances, [])

    def test_confirm_is_idempotent(self):
        book = SettlementBook()
        book.import_difference(diff('E17', 'amount', 'deviation'))
        preview = book.preview()
        book.confirm(preview)
        book.confirm(preview)
        self.assertEqual(len(book.issuances), 1)

    def test_stale_preview_does_not_overdraw_coupon(self):
        book = SettlementBook(coupons=[Coupon('Q')])
        book.import_difference(diff('A', 'amount', 'deviation'))
        stale = book.preview()

        book.import_difference(diff('B', 'amount', 'deviation'))
        fresh = book.preview()
        book.confirm(fresh)

        receipt = book.confirm(stale)
        self.assertEqual(len([x for x in book.issuances if x.active]), 1)
        self.assertEqual([x.document_no for x in receipt.returned], ['A'])


class TestImportShapes(unittest.TestCase):
    def test_single_mapping(self):
        book = SettlementBook()
        record = book.import_difference({
            'storehouse': '东仓',
            'original_no': 'E17',
            'source_revision_no': 'r1',
            'check_item_no': 'amount',
            'difference_type': '计量偏差',
            'value': 100,
        })
        self.assertEqual(record.warehouse, EAST)
        self.assertEqual(record.document_no, 'E17')
        self.assertEqual(record.kind, 'deviation')

    def test_grouped_mapping(self):
        book = SettlementBook()
        book.import_differences({
            'E17': [diff('E17', 'amount', 'deviation')],
            'E18': [diff('E18', 'field', 'missing')],
        })
        self.assertEqual(book.documents(), ['E17', 'E18'])

    def test_validation_error_with_coordinates(self):
        book = SettlementBook()
        error = ValidationError([Deviation(3, 10)])
        book.import_differences(
            error,
            warehouse=EAST,
            document_no='E17',
            revision_no='r1',
            item_no='amount',
        )
        record = book._documents[(EAST, 'E17')].current_records()[0]
        self.assertEqual(record.kind, 'deviation')


class TestCompatibility(unittest.TestCase):
    def test_accepted_still_works(self):
        from datatest import accepted, validate, Extra

        with accepted(Extra('EMPTY')):
            validate(['A', 'EMPTY'], {'A'})

    def test_public_exports(self):
        import datatest
        self.assertIs(datatest.SettlementBook, SettlementBook)
        self.assertIs(datatest.Coupon, Coupon)
        self.assertIs(datatest.settle, settle)


if __name__ == '__main__':
    unittest.main()


class TestRecordShapes(unittest.TestCase):
    def test_namedtuple_rows(self):
        from collections import namedtuple
        Row = namedtuple(
            'Row',
            'warehouse document_no revision_no item_no kind value',
        )
        book = SettlementBook()
        record = book.import_difference(
            Row('east', 'E17', 'r1', 'amount', 'deviation', 100))
        self.assertEqual(record.document_no, 'E17')
        self.assertEqual(record.kind, 'deviation')

    def test_chinese_field_aliases(self):
        book = SettlementBook()
        record = book.import_difference({
            '仓库': '东仓',
            '原单号': 'E17',
            '源修订号': 'r1',
            '校验项编号': 'amount',
            '校验项类型': '缺字段',
        })
        self.assertEqual(record.warehouse, 'east')
        self.assertEqual(record.kind, 'missing')

    def test_receipt_query_aliases(self):
        book = SettlementBook()
        book.import_difference(diff('E17', 'amount', 'deviation'))
        receipt = book.confirm(book.preview())
        self.assertEqual(
            len(receipt.find_issuance(doc='E17', rev='r1', item='amount')),
            1,
        )

    def test_batch_revision_import(self):
        book = SettlementBook()
        book.import_revision([
            diff('E17', 'amount', 'deviation', revision_no='r1'),
            diff('E18', 'field', 'missing', revision_no='r1'),
        ])
        self.assertEqual(book.documents(), ['E17', 'E18'])

    def test_book_settle_error(self):
        book = SettlementBook()
        preview = book.settle_error(
            ValidationError([Deviation(3, 10)]),
            warehouse='east',
            document_no='E17',
            revision_no='r1',
            item_no='amount',
        )
        self.assertIsInstance(preview, SettlementPreview)
        self.assertEqual(preview.released, ['E17'])
