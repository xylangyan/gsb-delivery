# coding: utf-8
"""
    sickle.tests.test_replay
    ~~~~~~~~~~~~~~~~~~~~~~~~

    Tests for offline replay of retained OAI-PMH responses.
"""
import unittest

import mock

from sickle import Sickle
from sickle.replay import (
    ReplayConflict, ReplayCorrectionError, ReplayIntegrityError,
    ReplayRun, ReplayTicket, ReplayTokenError, VIEW_ALL, VIEW_DELETED,
    VIEW_LIVE, REPO_BOTH, REPO_DELETED, REPO_LIVE,
    compare_pages, correction_receipt, normalize_pages, pages_from_xml,
    ticket_from_pages,
)


def record(identifier, deleted=False):
    if deleted:
        return (
            '<record><header status="deleted">'
            '<identifier>%s</identifier><datestamp>%s</datestamp>'
            '</header></record>' % (identifier, identifier))
    return (
        '<record><header><identifier>%s</identifier>'
        '<datestamp>%s</datestamp></header>'
        '<metadata><oai_dc:dc '
        'xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>%s</dc:title></oai_dc:dc></metadata></record>'
        % (identifier, identifier, identifier))


def page(body, token=None, present=True, verb='ListRecords',
         request_extra='metadataPrefix="oai_dc"', cursor=None,
         complete_list_size=None):
    if present:
        attributes = ''
        if cursor is not None:
            attributes += ' cursor="%s"' % cursor
        if complete_list_size is not None:
            attributes += ' completeListSize="%s"' % complete_list_size
        token_xml = '<resumptionToken%s>%s</resumptionToken>' % (
            attributes, token if token is not None else '')
    else:
        token_xml = ''
    return (
        '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
        '<responseDate>2020-01-01T00:00:00Z</responseDate>'
        '<request verb="%s" %s>http://example.test/oai</request>'
        '<%s>%s%s</%s></OAI-PMH>'
        % (verb, request_extra, verb, body, token_xml, verb))


def make_pages():
    first = page(record('A') + record('X', deleted=True) + record('B'),
                 token='t1', cursor='0', complete_list_size='4')
    second = page(record('Y', deleted=True), token='t2')
    final = page(record('C'), token='', cursor='3')
    return pages_from_xml([first, second, final])


class TestReplayScenario(unittest.TestCase):

    def setUp(self):
        self.pages = make_pages()

    def test_real_token_chain_and_request_positions(self):
        run = ReplayRun(ReplayTicket(), self.pages, repository=REPO_LIVE,
                        view=VIEW_LIVE)
        self.assertEqual(['A', 'B', 'C'], [d.identifier for d in run])
        self.assertEqual([0, 1, 2], [b['page'] for b in run.request_log()])
        self.assertEqual(
            [None, 't1', 't2'],
            [b['request']['resumptionToken'] for b in run.request_log()])
        self.assertEqual(
            ['t1', 't2', None],
            [b['response_token']['text'] for b in run.request_log()])

    def test_ignore_deleted_does_not_emit_deletions(self):
        run = ReplayRun(ReplayTicket(view=VIEW_DELETED), self.pages,
                        repository=REPO_LIVE, view=VIEW_DELETED)
        self.assertEqual([], [d.identifier for d in run])

    def test_deletions_still_hold_original_positions(self):
        run = ReplayRun(ReplayTicket(), self.pages, repository=REPO_DELETED,
                        view=VIEW_DELETED)
        deliveries = list(run)
        identifiers = [d.identifier for d in deliveries]
        positions = [(d.page_index, d.item.position) for d in deliveries]
        self.assertEqual(['X', 'Y'], identifiers)
        self.assertEqual([(0, 1), (1, 0)], positions)

    def test_confirmed_and_delivered_are_not_resent_live(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A'], delivered=['B'],
            filtered=['X'], secret='secret')
        run = ReplayRun(ticket, self.pages, repository=REPO_LIVE,
                        view=VIEW_LIVE)
        self.assertEqual(['C'], [d.identifier for d in run])
        self.assertEqual(1, len(ticket.confirmed_positions()))
        self.assertEqual(
            {'live|live': {'confirmed': 1, 'delivered': 2,
                           'filtered': 2},
             'live': {'confirmed': 1, 'delivered': 2}},
            ticket.registered_counts())

    def test_two_repositories_ordered_outboxes(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A'], delivered=['B'],
            filtered=['X'], secret='secret')
        live_run = ReplayRun(ticket, self.pages, repository=REPO_LIVE)
        live_run.drive()
        deleted_run = ReplayRun(ticket, self.pages,
                                repository=REPO_DELETED)
        deleted_run.drive()
        both_run = ReplayRun(ticket, self.pages, repository=REPO_BOTH)
        both_run.drive()
        self.assertEqual(['C'], [d['identifier']
                                 for d in live_run.ordered_outbox()])
        self.assertEqual(['X', 'Y'], [d['identifier']
                                      for d in deleted_run.ordered_outbox()])
        self.assertEqual(['A', 'X', 'B', 'Y', 'C'],
                         [d['identifier']
                          for d in both_run.ordered_outbox(REPO_BOTH)])

    def test_acknowledged_ledger_survives_replay(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A', 'B'], filtered=['X'],
            secret='secret')
        run = ReplayRun(ticket, self.pages, repository=REPO_LIVE)
        self.assertEqual(['C'], [d.identifier for d in run.drive()])
        self.assertEqual(['A', 'B'], sorted(
            item['identifier'] for item in
            ticket.confirmed_positions()))
        self.assertTrue(ticket.verify())

    def test_empty_token_ends_replay(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A', 'B', 'C'], filtered=['X'],
            secret='secret')
        run = ReplayRun(ticket, self.pages, repository=REPO_LIVE)
        run.finish()
        self.assertTrue(run.fingerprint()['finished'])
        again = ReplayRun(ticket, self.pages, repository=REPO_LIVE)
        self.assertEqual([], [d.identifier for d in again])

    def test_legacy_ticket_replays_from_old_token(self):
        legacy = ReplayTicket(
            repository=REPO_LIVE, view=VIEW_LIVE,
            request={'verb': 'ListRecords', 'metadataPrefix': 'oai_dc'},
            token='t2', verb='ListRecords', secret='secret')
        run = ReplayRun(legacy, self.pages, repository=REPO_LIVE)
        self.assertEqual(['C'], [d.identifier for d in run])
        self.assertTrue(run.legacy)

    def test_cursor_and_complete_list_size_are_material_only(self):
        run = ReplayRun(ReplayTicket(), self.pages, repository=REPO_LIVE)
        [d for d in run]
        self.assertEqual(
            '4', run.request_log()[0]['response_token']['completeListSize'])
        self.assertEqual('0', run.request_log()[0]['response_token']['cursor'])

    def test_sickle_replay_entry_point(self):
        sickle = Sickle('http://example.test/oai')
        run = sickle.replay(self.pages)
        self.assertEqual(['A', 'B', 'C'], [d.identifier for d in run])


class TestCorrectionReceipts(unittest.TestCase):

    def setUp(self):
        self.pages = make_pages()
        self.base = self.pages[0]

    def _correction(self):
        changed = page(record('A') + record('N') +
                       record('X', deleted=True) + record('B'), token='t1')
        current = pages_from_xml([changed])[0]
        return current

    def _receipt(self, current):
        mappings = [
            {'old_position': 0, 'new_position': 0, 'retained': True},
            {'old_position': 1, 'new_position': 2, 'retained': True},
            {'old_position': 2, 'new_position': 3, 'retained': True},
            {'old_position': None, 'new_position': 1, 'retained': False},
        ]
        return correction_receipt(self.base, current, mappings,
                                  secret='correction')

    def test_page_change_without_receipt_is_conflict(self):
        current = self._correction()
        correction = compare_pages(self.base, current)
        self.assertEqual(['page_changed_without_receipt'],
                         [c.reason for c in correction.conflicts])
        with self.assertRaises(ReplayConflict):
            ReplayRun(ticket_from_pages(self.pages, secret='secret'),
                      [current] + self.pages[1:], repository=REPO_LIVE,
                      strict=True)

    def test_signed_receipt_maps_retained_positions(self):
        current = self._correction()
        receipt = self._receipt(current)
        correction = compare_pages(self.base, current, receipt=receipt,
                                  secret='correction')
        self.assertEqual(
            [(0, 0), (1, 2), (2, 3)],
            [(record['old_position'], record['new_position'])
             for record in correction.retained])
        self.assertEqual(['new_without_old_counterpart'],
                         [entry.reason for entry in correction.pending])
        self.assertIn('item_hash', correction.pending[0].evidence[
            'new_item'])

    def test_receipt_binds_request_and_both_pages(self):
        current = self._correction()
        receipt = self._receipt(current)
        other = page(record('A') + record('N'), token='t1')
        # A receipt for another page cannot be reused.
        foreign = correction_receipt(
            self.base, pages_from_xml([other])[0], receipt.mappings,
            secret='correction')
        with self.assertRaises(ReplayCorrectionError):
            compare_pages(self.base, current, receipt=foreign,
                          secret='correction')
        # A wrong secret must fail verification.
        with self.assertRaises(ReplayIntegrityError):
            compare_pages(self.base, current, receipt=receipt,
                          secret='different')

    def test_retained_confirmation_follows_receipt(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A', 'B'], filtered=['X'],
            secret='secret')

                # A changed page without a receipt must not let old indexes slip.
        with self.assertRaises(ReplayConflict):
            ReplayRun(ticket, [self._correction()] + self.pages[1:],
                      repository=REPO_LIVE, start_page=0)

        # With a valid receipt the confirmed A remains confirmed at its new
        # position, while the new item is withheld for review.
        receipt = self._receipt(self._correction())
        run = ReplayRun(ticket, [self._correction()] + self.pages[1:],
                        repository=REPO_LIVE,
                        correction_secret='correction', receipts=[receipt])
        self.assertEqual(['C'], [d.identifier for d in run])
        self.assertTrue(ticket.verify())

    def test_unmatched_old_item_goes_to_pending(self):
        pages = make_pages()
        base = pages[0]
        changed = page(record('X', deleted=True) + record('B'), token='t1')
        current = pages_from_xml([changed])[0]
        ticket = ticket_from_pages(
            pages, confirmed=['A'], filtered=['X'], secret='secret')
        mappings = [
            {'old_position': 1, 'new_position': 0, 'retained': True},
            {'old_position': 2, 'new_position': 1, 'retained': True},
        ]
        receipt = correction_receipt(base, current, mappings,
                                     secret='correction')
        run = ReplayRun(ticket, [current] + pages[1:],
                        repository=REPO_LIVE,
                        correction_secret='correction', receipts=[receipt])
        self.assertEqual(['old_item_without_correspondence'],
                         [entry.reason for entry in run.pending])
        self.assertEqual('A', run.pending[0].identifier)
        self.assertEqual(['B', 'C'], [d.identifier for d in run])
        pending = [item for item in ticket.items
                   if item['identifier'] == 'A' and item['page'] == 0]
        self.assertEqual('pending_review', pending[0]['state'])

    def test_replay_shows_pending_new_item_once(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A', 'B'], filtered=['X'],
            secret='secret')
        receipt = self._receipt(self._correction())
        run = ReplayRun(ticket, [self._correction()] + self.pages[1:],
                        repository=REPO_LIVE,
                        correction_secret='correction', receipts=[receipt])
        self.assertEqual(['new_without_old_counterpart'],
                         [entry.reason for entry in run.pending])
        self.assertEqual(['C'], [d.identifier for d in run])
        self.assertEqual(
            ['A', 'B'],
            sorted(item['identifier']
                   for item in ticket.confirmed_positions()))


class TestReplayIdentity(unittest.TestCase):

    def test_same_token_other_verb_is_not_borrowed(self):
        records = page(record('A'), token='same',
                       request_extra='metadataPrefix="oai_dc"')
        identifiers = page(
            '<header><identifier>H</identifier></header>', token='same',
            verb='ListIdentifiers',
            request_extra='metadataPrefix="oai_dc"')
        pages = pages_from_xml([records, identifiers])
        with self.assertRaises(ReplayTokenError):
            ReplayRun(ReplayTicket(), pages, repository=REPO_LIVE,
                      strict=True)

    def test_same_token_other_set_is_not_borrowed(self):
        first = page(record('A'), token='same')
        second = page(record('B'), token='same',
                      request_extra='metadataPrefix="oai_dc" set="other"')
        pages = pages_from_xml([first, second])
        with self.assertRaises(ReplayTokenError):
            ReplayRun(ReplayTicket(), pages, repository=REPO_LIVE,
                      strict=True)

    def test_resumption_token_is_real_value(self):
        first = page(record('A'), token='first')
        second = page(record('B'), token='second')
        final = page(record('C'), token='')
        pages = pages_from_xml([first, second, final])
        run = ReplayRun(ReplayTicket(), pages, repository=REPO_LIVE)
        self.assertEqual(['A', 'B', 'C'], [d.identifier for d in run])
        self.assertEqual('first', run.request_log()[1][
            'request']['resumptionToken'])
        self.assertEqual('second', run.request_log()[2][
            'request']['resumptionToken'])




class TestViewAndRepositorySwitches(unittest.TestCase):

    def setUp(self):
        self.pages = make_pages()
        self.ticket = ticket_from_pages(
            self.pages, confirmed=['A'], delivered=['B'],
            filtered=['X'], secret='secret')

    def test_live_view_skips_confirmed_and_delivered(self):
        run = ReplayRun(self.ticket, self.pages, repository=REPO_LIVE,
                        view=VIEW_LIVE)
        self.assertEqual(['C'], [d.identifier for d in run])
        self.assertEqual(['A'], [item['identifier']
                                 for item in self.ticket.confirmed_positions()])

    def test_switched_view_reoffers_unacknowledged(self):
        run = ReplayRun(self.ticket, self.pages, repository=REPO_LIVE,
                        view=VIEW_ALL)
        self.assertEqual(['B', 'C'], [d.identifier for d in run])
        self.assertEqual(['A'], [item['identifier']
                                 for item in self.ticket.confirmed_positions()])

    def test_confirmed_item_never_resent_after_view_switch(self):
        ticket = ticket_from_pages(
            self.pages, confirmed=['A', 'B'],
            filtered=['X'], secret='secret')
        run = ReplayRun(ticket, self.pages, repository=REPO_LIVE,
                        view=VIEW_ALL)
        self.assertEqual(['C'], [d.identifier for d in run])

    def test_deletion_repo_gets_only_deletions(self):
        run = ReplayRun(self.ticket, self.pages, repository=REPO_DELETED)
        self.assertEqual(['X', 'Y'], [d.identifier for d in run])

    def test_both_repository_ordered_outbox(self):
        run = ReplayRun(self.ticket, self.pages, repository=REPO_BOTH)
        self.assertEqual(['A', 'X', 'B', 'Y', 'C'],
                         [d.identifier for d in run])
        self.assertEqual(['A', 'X', 'B', 'Y', 'C'],
                         [d['identifier']
                          for d in run.ordered_outbox(REPO_BOTH)])

    def test_shared_ticket_two_repository_helper(self):
        from sickle.replay import replay_repositories
        runs = replay_repositories(self.pages, ticket=self.ticket)
        live = runs[REPO_LIVE]
        deleted = runs[REPO_DELETED]
        live.drive()
        deleted.drive()
        self.assertEqual(['C'], [d['identifier']
                                 for d in live.ordered_outbox()])
        self.assertEqual(['X', 'Y'], [d['identifier']
                                      for d in deleted.ordered_outbox()])
        self.assertTrue(self.ticket.verify())

    def test_confirmation_account_before_after(self):
        run = ReplayRun(self.ticket, self.pages, repository=REPO_LIVE)
        run.drive()
        account = run.confirmation_account()
        self.assertEqual(
            (['A'], ['A']),
            ([item['identifier'] for item in account['before']],
             [item['identifier'] for item in account['after']]))
        self.assertEqual(['C'], [d.identifier for d in run.delivered])
        run.delivered[0].confirm()
        account = run.confirmation_account()
        self.assertEqual(
            ['A', 'C'],
            sorted(item['identifier'] for item in account['after']))


class TestEmbeddedReceipts(unittest.TestCase):

    def test_receipt_embedded_in_correction_response(self):
        from lxml import etree
        pages = make_pages()
        base = pages[0]
        changed = page(record('A') + record('N') +
                       record('X', deleted=True) + record('B'), token='t1')
        current = pages_from_xml([changed])[0]
        mappings = [
            {'old_position': 0, 'new_position': 0, 'retained': True},
            {'old_position': 1, 'new_position': 2, 'retained': True},
            {'old_position': 2, 'new_position': 3, 'retained': True},
            {'old_position': None, 'new_position': 1, 'retained': False},
        ]
        receipt = correction_receipt(base, current, mappings,
                                     secret='correction')
        root = etree.XML(etree.tostring(current.xml))
        root.append(receipt.to_xml())
        embedded = pages_from_xml([etree.tostring(root, encoding='unicode')])[0]

        ticket = ticket_from_pages(
            pages, confirmed=['A', 'B'], filtered=['X'], secret='secret')
        run = ReplayRun(ticket, [embedded] + pages[1:],
                        repository=REPO_LIVE,
                        correction_secret='correction')
        self.assertEqual(['C'], [d.identifier for d in run])
        self.assertEqual(['new_without_old_counterpart'],
                         [entry.reason for entry in run.pending])

    def test_receipt_in_wrong_scope_is_rejected(self):
        from lxml import etree
        pages = make_pages()
        base = pages[0]
        changed = page(record('A') + record('N'), token='t1')
        current = pages_from_xml([changed])[0]
        # Receipt binds a page from a different set.
        other_base = page(record('A') + record('B'), token='t1',
                          request_extra='metadataPrefix="oai_dc" set="other"')
        other = pages_from_xml([other_base])[0]
        mappings = [{'old_position': 0, 'new_position': 0,
                     'retained': True}]
        receipt = correction_receipt(other, current, mappings,
                                     secret='correction')
        root = etree.XML(etree.tostring(current.xml))
        root.append(receipt.to_xml())
        embedded = pages_from_xml([etree.tostring(root, encoding='unicode')])[0]
        with self.assertRaises(ReplayCorrectionError):
            compare_pages(base, embedded, secret='correction')


class TestSickleEntryPoint(unittest.TestCase):

    def test_replay_with_receipt_keyword(self):
        sickle = Sickle('http://example.test/oai')
        pages = make_pages()
        ticket = ticket_from_pages(
            pages, confirmed=['A'], delivered=['B'], filtered=['X'],
            secret='secret')
        run = sickle.replay(pages, ticket=ticket)
        self.assertEqual(['C'], [d.identifier for d in run])

    def test_replay_ignore_deleted_spelling(self):
        sickle = Sickle('http://example.test/oai')
        run = sickle.replay(make_pages(), ignore_deleted=True)
        self.assertEqual(['A', 'B', 'C'], [d.identifier for d in run])

    def test_replay_never_calls_harvest(self):
        sickle = Sickle('http://example.test/oai')
        with mock.patch('sickle.app.Sickle.harvest',
                        mock.Mock(side_effect=AssertionError(
                            'replay attempted an HTTP request'))) as harvest:
            run = sickle.replay(make_pages())
            self.assertEqual(['A', 'B', 'C'], [d.identifier for d in run])
        self.assertFalse(harvest.called)
