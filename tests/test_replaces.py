# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals

import os
import shutil
import tempfile

import pytest

import dawg_python
from dawg_python.replaces import (BatchConflict, BatchJob, GlyphDecision,
                                  SharedGlyphLedger, glyph_decision)

from . import dawgbuild


@pytest.fixture
def workdir():
    path = tempfile.mkdtemp()
    try:
        yield path
    finally:
        shutil.rmtree(path)


def bytes_dawg(workdir, entries, name='library.dawg'):
    path = os.path.join(workdir, name)
    dawgbuild.bytes_items(path, entries)
    return dawg_python.BytesDAWG().load(path)


class TestRuleScenarios(object):

    def test_two_edits_and_bulk_are_equal_cost_witnesses(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x01\x00'), ('MN', b'\x02\x00'), ('M乙', b'\x03\x00')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1),
            (3, 6): ('N', 1),
            (0, 6): ('MN', 2),
        })
        matches = d.match_replaces('甲乙', replaces, approved={
            b'\x01\x00', b'\x02\x00'})

        assert len(matches) == 1
        match = matches[0]
        assert match.word == 'MN'
        assert match.cost == 2
        assert match.payloads == [b'\x01\x00', b'\x02\x00']
        assert [w.ranges for w in match.witnesses] == [
            ((0, 6),), ((0, 3), (3, 6))]
        assert match.ranges() == ((0, 6),)

    def test_real_key_order_first_then_cheapest(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x08'), ('MN', b'\x09'), ('M乙', b'\x07')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1), (3, 6): ('N', 1), (0, 6): ('MN', 2)})

        cheapest = d.first_replaces('甲乙', replaces)
        assert [m.word for m in cheapest] == ['M乙']
        assert cheapest[0].cost == 1

        everything = d.match_replaces('甲乙', replaces)
        assert [m.word for m in everything] == ['M乙', 'MN']
        assert everything[1].payloads == [b'\x08', b'\x09']

    def test_retained_original_disables_bulk_rule(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x01\x00'), ('MN', b'\x02\x00'), ('M乙', b'\x03\x00')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1), (3, 6): ('N', 1), (0, 6): ('MN', 2)},
            retains=[(3, 6)])
        matches = d.match_replaces('甲乙', replaces, approved={
            b'\x01\x00', b'\x02\x00'})
        assert matches == []

    def test_retaining_original_is_free(self, workdir):
        d = bytes_dawg(workdir, [('M乙', b'\x07')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1), (3, 6): ('N', 1), (0, 6): ('MN', 2)},
            retains=[(3, 6)])
        matches = d.match_replaces('甲乙', replaces, approved={b'\x07'})
        assert [m.word for m in matches] == ['M乙']
        assert matches[0].cost == 1
        assert matches[0].ranges() == ((0, 3),)

    def test_distinct_ids_are_not_merged_by_payload(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x04'), ('M乙', b'\x04'), ('MN', b'\x05')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1), (0, 6): ('MN', 2)})
        matches = d.match_replaces('甲乙', replaces)
        assert [m.word for m in matches] == ['M乙', 'MN']
        assert matches[0].payloads == [b'\x04']
        assert matches[1].payloads == [b'\x04', b'\x05']

    def test_plain_scale_rule_is_a_pattern(self, workdir):
        d = bytes_dawg(workdir, [('MN', b'\x01'), ('XMNX', b'\x02')])
        replaces = dawg_python.DAWG.compile_replaces({(0, 6): ('MN', 2)})
        matches = d.match_replaces('甲乙', replaces)
        assert [m.word for m in matches] == ['MN']

    def test_aliases_compete_on_cost(self, workdir):
        d = bytes_dawg(workdir, [('M', b'\x01'), ('MN', b'\x02')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): [('M', 1), ('MN', 2), ('M乙', 3)]})
        cheapest = d.first_replaces('甲', replaces)
        assert [m.word for m in cheapest] == ['M']
        every = d.match_replaces('甲', replaces)
        assert [m.word for m in every] == ['M', 'MN']

    def test_cheapest_per_complete_word(self, workdir):
        d = bytes_dawg(workdir, [('M乙', b'\x01'), ('MN', b'\x02')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): [('M', 1)], (3, 6): [('N', 1), ('乙', 2)],
            (0, 6): [('MN', 2)]})
        matches = d.match_replaces('甲乙', replaces)
        assert dict((m.word, m.cost) for m in matches) == {
            'M乙': 1, 'MN': 2}

    def test_divergence_reports_still_disputed_bytes(self, workdir):
        d = bytes_dawg(workdir, [('M乙', b'\x01')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1), (0, 6): ('M乙', 1)})
        match = d.match_word('甲乙', replaces, 'M乙')
        assert match.cost == 1
        assert [w.ranges for w in match.witnesses] == [
            ((0, 6),), ((0, 3),)]
        assert match.divergences() == ((3, 6),)


class TestGlyphDecisions(object):

    def setUpMatches(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x08'), ('MN', b'\x09'), ('M乙', b'\x07')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1, 'mould-jia'),
            (3, 6): ('N', 1, 'mould-yi'),
            (0, 6): ('MN', 2, 'mould-bulk'),
        })
        return d, replaces

    def test_shared_glyph_conflict_is_unsatisfiable(self, workdir):
        d, replaces = self.setUpMatches(workdir)
        rows = [
            BatchJob('甲乙', approved={b'\x08'},
                     decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                              allowed=True)], label='row1'),
            BatchJob('甲乙', approved={b'\x07'},
                     decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                              allowed=False)], label='row2'),
        ]
        with pytest.raises(BatchConflict) as error:
            d.match_jobs(rows, replaces)
        assert error.value.glyph == 'mould-yi'

    def test_undeclared_rows_are_independent(self, workdir):
        d, replaces = self.setUpMatches(workdir)
        rows = [
            BatchJob('甲乙', approved={b'\x08'}, label='row1'),
            BatchJob('甲乙', approved={b'\x07'}, label='row2'),
        ]
        entries = d.match_jobs(rows, replaces)
        assert [(e.word, e.payloads) for e in entries] == [
            ('M乙', [b'\x07']), ('MN', [b'\x08'])]

    def test_shared_glyph_charge_is_counted_once(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x08'), ('MN', b'\x09'), ('M乙', b'\x07')])
        row1_map = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1, 'mould-jia'),
            (3, 6): ('N', 1, 'mould-yi'),
        })
        row2_map = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1, 'mould-jia'),
            (3, 6): ('N', 1, 'mould-yi'),
            (0, 6): ('MN', 2, 'mould-bulk'),
        })
        rows = [
            BatchJob('甲乙', approved={b'\x08'}, label='row1',
                     replaces=row1_map,
                     decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                              allowed=True)]),
            BatchJob('甲乙', approved={b'\x09'}, label='row2',
                     replaces=row2_map,
                     decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                              allowed=True)]),
        ]
        ledger = SharedGlyphLedger()
        entries = d.match_jobs(rows, row1_map, ledger=ledger)
        assert [e.word for e in entries] == ['MN']
        mn = entries[0]
        assert mn.payloads == [b'\x08', b'\x09']
        assert 'mould-yi' in ledger.charged
        yi_ranges = [span for witness, label, _ in mn.witnesses
                     if label == 'row2' for span in witness.ranges]
        assert (0, 6) in yi_ranges
        split = [witness for witness, label, _ in mn.witnesses
                 if label == 'row2' and (3, 6) in witness.ranges]
        assert split, "two-edit witness should still be reported"

    def test_fallback_row_restores_single_choice(self, workdir):
        d, replaces = self.setUpMatches(workdir)
        row2_literal = BatchJob('甲乙', approved={b'\x07'}, label='row2b',
                                decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                                         allowed=False)])
        row2_edit = BatchJob('甲乙', approved={b'\x09'}, label='row2',
                             decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                                      allowed=True)],
                             fallbacks=[row2_literal])
        row1 = BatchJob('甲乙', approved={b'\x08'}, label='row1',
                        decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                                 allowed=True)])
        entries = d.match_jobs([row1, row2_edit], replaces)
        assert [e.word for e in entries] == ['MN']
        assert entries[0].payloads == [b'\x08', b'\x09']

    def test_same_word_keeps_each_rows_real_id(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x08'), ('MN', b'\x09'), ('M乙', b'\x07')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1, 'mould-jia'),
            (3, 6): ('N', 1, 'mould-yi'),
            (0, 6): ('MN', 2, 'mould-bulk'),
        })
        rows = [
            BatchJob('甲乙', approved={b'\x08'}, label='ticket1',
                     replaces=replaces,
                     decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                              allowed=True)]),
            BatchJob('甲乙', approved={b'\x09'}, label='ticket2',
                     replaces=replaces,
                     decisions=[GlyphDecision('mould-yi', [(3, 6)],
                                              allowed=True)]),
        ]
        entries = d.match_jobs(rows, replaces)
        assert [e.word for e in entries] == ['MN']
        assert entries[0].payloads == [b'\x08', b'\x09']
        labels = [label for _, label, _ in entries[0].witnesses]
        assert 'ticket1' in labels and 'ticket2' in labels

    def test_fallback_resolves_a_previously_conflicting_row(self, workdir):
        d = bytes_dawg(workdir, [
            ('MN', b'\x08'), ('MN', b'\x09'), ('M乙', b'\x07')])
        replaces = dawg_python.DAWG.compile_replaces({
            (0, 3): ('M', 1, 'mould-jia'),
            (3, 6): ('N', 1, 'mould-yi'),
            (0, 6): ('MN', 2, 'mould-bulk'),
        })
        row2_fallback = BatchJob(
            '甲乙', approved={b'\x09'}, label='row2-fallback', replaces=replaces,
            decisions=[GlyphDecision('mould-yi', [(3, 6)], allowed=True)])
        row2 = BatchJob(
            '甲乙', approved={b'\x09'}, label='row2', replaces=replaces,
            decisions=[GlyphDecision('mould-yi', [(3, 6)], allowed=False)],
            fallbacks=[row2_fallback])
        row1 = BatchJob(
            '甲乙', approved={b'\x08'}, label='row1', replaces=replaces,
            decisions=[GlyphDecision('mould-yi', [(3, 6)], allowed=True)])
        entries = d.match_jobs([row1, row2], replaces)
        assert [e.word for e in entries] == ['MN']
        assert entries[0].payloads == [b'\x08', b'\x09']
