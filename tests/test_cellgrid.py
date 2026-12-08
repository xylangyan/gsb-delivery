"""
Acceptance tests for physical cell-position tracing (GSB1109-PERSONAL-62313).

These exercises the full story: sparse physical grid slots with omitted
empty positions, compacted arrays, original names with leading zeros,
nested lists, custom separators, alias evidence merging/splitting,
version-pinned signed corrections with concurrent same-number inserts,
add/delete/reopen distinction, the 8 MiB sparse-memory budget and
validation-call scaling.  The classic FormEncode calls stay untouched.
"""

import re
import tracemalloc

import pytest

from formencode import Schema, ForEach, validators, htmlfill
from formencode.api import Invalid, FancyValidator
from formencode.variabledecode import variable_decode, variable_encode
from formencode import cellgrid
from formencode.cellgrid import (
    CellTrace, CellLedger, Correction, CorrectionConflict,
    InspectionForm, decode_with_trace, render_with_cells,
    parse_field_name, extract_field_names,
    MEMORY_LIMIT_8_MIB, CellMemoryLimitExceeded,
)


def control_tag(html, name):
    pattern = r'<(?:input|textarea|select)\b[^>]*\bname="%s"[^>]*>' % re.escape(
        name)
    match = re.search(pattern, html)
    return match.group(0) if match else None


def control_has_error(html, name):
    tag = control_tag(html, name)
    return bool(tag and 'class="error"' in tag)


def make_row_schema():
    class Row(Schema):
        name = validators.NotEmpty()
        score = validators.Int()

    return Row


def make_form_schema(row=None):
    row = row or make_row_schema()

    class InspectionFormSchema(Schema):
        rows = ForEach(row())

    return InspectionFormSchema


PHYSICAL_SUBMISSION = {
    'rows-0007.name': 'Alpha',
    'rows-0007.score': '10',
    'rows-0009.name': 'Beta',
    'rows-0009.score': 'bad',
}

PHYSICAL_TEMPLATE = '''<form method="post">
<table>
  <tr>
    <td><input type="text" name="rows-0007.name" value=""></td>
    <td><input type="text" name="rows-0007.score" value=""></td>
  </tr>
  <tr>
    <td><input type="text" name="rows-0009.name" value=""></td>
    <td><input type="text" name="rows-0009.score" value=""></td>
  </tr>
</table>
</form>'''


class TestParseFieldName:

    def test_preserves_leading_zero_spelling_and_physical_position(self):
        parsed = parse_field_name('rows-0007.score')
        index_tokens = [token for kind, token in parsed.tokens
                         if kind == 'index']
        assert len(index_tokens) == 1
        token = index_tokens[0]
        assert token.list_name == 'rows'
        assert token.raw == '0007'
        assert token.position == 7
        assert [kind for kind, _ in parsed.tokens] == [
            'index', 'key']

    def test_alias_signature_ignores_leading_zeros(self):
        assert normalize('rows-7.name') == normalize('rows-0007.name')
        assert normalize('rows-0007.name') != normalize('rows-0008.name')

    def test_custom_separators(self):
        parsed = parse_field_name('inspection_1000000/items_0003/name',
                                  dict_char='/', list_char='_')
        indexes = [(t.list_name, t.raw, t.position)
                   for kind, t in parsed.tokens if kind == 'index']
        assert indexes == [('inspection', '1000000', 1000000),
                           ('items', '0003', 3)]
        assert [t for kind, t in parsed.tokens if kind == 'key'] == ['name']

    def test_non_numeric_suffix_is_literal_key(self):
        parsed = parse_field_name('a-first_name', list_char='-')
        assert parsed.tokens == (('key', 'a-first_name'),)


def normalize(name, dict_char='.', list_char='-'):
    return cellgrid.normalize_signature(name, dict_char, list_char)


class TestTracedDecode:

    def test_compaction_maps_back_to_physical_slots(self):
        nested, trace = decode_with_trace(PHYSICAL_SUBMISSION)
        assert nested == {
            'rows': [
                {'name': 'Alpha', 'score': '10'},
                {'name': 'Beta', 'score': 'bad'},
            ]}
        rows_map = trace.list_maps[('rows',)]
        assert rows_map.compact_order == [7, 9]
        assert rows_map.rank == {7: 0, 9: 1}
        assert rows_map.slots[9].preferred_raw() == '0009'

    def test_traced_decode_matches_plain_decode(self):
        trace = CellTrace()
        traced = trace.decode(PHYSICAL_SUBMISSION)
        assert traced == variable_decode(PHYSICAL_SUBMISSION)

    def test_sparse_gap_at_huge_position_stays_sparse(self):
        submission = {
            'grid-1000000.name': 'a',
            'grid-500000.name': 'b',
            'grid-999999.name': 'c',
        }
        nested, trace = decode_with_trace(submission)
        assert [row['name'] for row in nested['grid']] == ['b', 'c', 'a']
        grid_map = trace.list_maps[('grid',)]
        assert grid_map.compact_order == [500000, 999999, 1000000]
        assert len(grid_map.compact_order) == 3
        assert trace.compact_name('grid-1000000.name') == 'grid-2.name'
        assert trace.reconstruct_name(('grid', 2, 'name')) == \
            'grid-1000000.name'

    def test_nested_lists_with_custom_separators(self):
        submission = {
            'inspection_1000000/items_0003/name': 'A',
            'inspection_1000000/items_0005/name': 'B',
            'inspection_500000/items_0001/name': 'C',
        }
        nested, trace = decode_with_trace(
            submission, dict_char='/', list_char='_')
        assert nested == {
            'inspection': [
                {'items': [{'name': 'C'}]},
                {'items': [{'name': 'A'}, {'name': 'B'}]},
            ]}
        outer = trace.list_maps[('inspection',)]
        assert outer.compact_order == [500000, 1000000]
        inner = trace.list_maps[('inspection', 1000000, 'items')]
        assert inner.compact_order == [3, 5]
        path = ('inspection', 1, 'items', 1, 'name')
        assert trace.reconstruct_name(path) == \
            'inspection_1000000/items_0005/name'

    def test_repetitions_padding_keeps_actual_ranks(self):
        submission = {'a-0': 'x', 'a--repetitions': '3'}
        trace = CellTrace()
        nested = trace.decode(submission)
        assert nested == {'a': ['x', '', '']}
        assert trace.list_maps[('a',)].rank == {0: 0}
        assert trace.list_maps[('a',)].padded_length == 3


class TestErrorPositionRoundTrip:

    def test_headline_error_returns_to_original_cell(self):
        schema = make_form_schema()()
        trace = CellTrace()
        nested = trace.decode(PHYSICAL_SUBMISSION)
        with pytest.raises(Invalid) as exc_info:
            schema.to_python(nested)
        error = exc_info.value
        tree = error.unpack_errors()
        assert tree == {'rows': [None, {'score':
                                        'Please enter an integer value'}]}
        compact_flat = error.unpack_errors(encode_variables=True)
        assert compact_flat == {'rows-1.score':
                                'Please enter an integer value'}
        original_flat = trace.translate_errors(error)
        assert dict(original_flat) == {
            'rows-0009.score': 'Please enter an integer value'}
        via_unpack = error.unpack_errors(cell_trace=trace)
        assert dict(via_unpack) == dict(original_flat)

    def test_inspection_form_marks_exact_control_in_rendered_html(self):
        outcome = InspectionForm(
            schema=make_form_schema(), template=PHYSICAL_TEMPLATE
        ).submit(PHYSICAL_SUBMISSION)
        assert outcome.valid is False
        assert dict(outcome.flat_errors) == {
            'rows-0009.score': 'Please enter an integer value'}
        assert outcome.template_errors == {
            'rows-0009.score': 'Please enter an integer value'}
        assert control_has_error(outcome.html, 'rows-0009.score')
        assert not control_has_error(outcome.html, 'rows-0009.name')
        assert not control_has_error(outcome.html, 'rows-0007.score')
        assert not control_has_error(outcome.html, 'rows-0007.name')
        score_tag = control_tag(outcome.html, 'rows-0009.score')
        assert 'value="bad"' in score_tag
        assert '<!-- for: rows-0009.score -->' in outcome.html

    def test_missing_sibling_field_reconstructs_physical_name(self):
        submission = {
            'rows-0007.name': 'Alpha',
            'rows-0009.name': 'Beta',
            'rows-0009.score': 'bad',
        }
        outcome = InspectionForm(
            schema=make_form_schema(), template=PHYSICAL_TEMPLATE
        ).submit(submission)
        flat = dict(outcome.flat_errors)
        assert 'rows-0007.score' in flat
        assert flat['rows-0007.score'] == 'Missing value'
        assert 'rows-0009.score' in flat

    def test_two_pages_keep_same_red_control(self):
        schema = make_form_schema()()
        trace = CellTrace()
        nested = trace.decode(PHYSICAL_SUBMISSION)
        with pytest.raises(Invalid) as exc_info:
            schema.to_python(nested)
        flat = trace.translate_errors(exc_info.value)
        first_page = htmlfill.render(
            PHYSICAL_TEMPLATE, defaults=PHYSICAL_SUBMISSION, errors=flat)
        edited_submission = dict(PHYSICAL_SUBMISSION)
        edited_submission['rows-0009.score'] = '12'
        second_trace = CellTrace()
        second_nested = second_trace.decode(edited_submission)
        assert schema.to_python(second_nested) == {
            'rows': [
                {'name': 'Alpha', 'score': 10},
                {'name': 'Beta', 'score': 12},
            ]}
        re_edit_page = htmlfill.render(
            PHYSICAL_TEMPLATE, defaults=edited_submission, errors={})
        red_first = {name for name in extract_field_names(PHYSICAL_TEMPLATE)
                     if control_has_error(first_page, name)}
        assert red_first == {'rows-0009.score'}
        assert 'class="error"' not in re_edit_page

    def test_render_with_cells_helper(self):
        html = render_with_cells(
            PHYSICAL_TEMPLATE, submission=PHYSICAL_SUBMISSION,
            schema=make_form_schema())
        assert control_has_error(html, 'rows-0009.score')
        assert not control_has_error(html, 'rows-0007.score')

    def test_nested_custom_separator_full_pipeline(self):
        template = (
            '<form>'
            '<input name="inspection_1000000/items_0003/name">'
            '<input name="inspection_1000000/items_0005/name">'
            '<input name="inspection_500000/items_0001/name">'
            '</form>')
        submission = {
            'inspection_1000000/items_0003/name': 'A',
            'inspection_1000000/items_0005/name': '',
            'inspection_500000/items_0001/name': 'C',
        }

        class Item(Schema):
            name = validators.NotEmpty()

        class Inspection(Schema):
            items = ForEach(Item())

        class NestedForm(Schema):
            inspection = ForEach(Inspection())

        outcome = InspectionForm(
            schema=NestedForm(), template=template,
            dict_char='/', list_char='_').submit(submission)
        assert outcome.error_tree == {
            'inspection': [None, {'items': [None,
                                            {'name': 'Please enter a value'}]}]}
        assert dict(outcome.flat_errors) == {
            'inspection_1000000/items_0005/name': 'Please enter a value'}
        assert control_has_error(
            outcome.html, 'inspection_1000000/items_0005/name')
        assert not control_has_error(
            outcome.html, 'inspection_1000000/items_0003/name')
        assert not control_has_error(
            outcome.html, 'inspection_500000/items_0001/name')
        tag = control_tag(
            outcome.html, 'inspection_1000000/items_0005/name')
        assert 'value=""' in tag


class TestAliases:

    def test_same_evidence_aliases_merge_to_one_item(self):
        report = CellTrace().resolve_aliases(
            {'cell-7': 'same-value', 'cell-0007': 'same-value'})
        group = report.groups[0]
        assert group.status == 'same_evidence'
        assert group.merged
        assert group.target_names == ['cell-7']
        assert report.canonical_evidence() == {'cell-7': 'same-value'}

    def test_template_preference_selects_current_spelling(self):
        report = CellTrace().resolve_aliases(
            {'cell-7': 'same-value', 'cell-0007': 'same-value'},
            prefer_names={'cell-0007'})
        group = report.groups[0]
        assert group.canonical_name == 'cell-0007'
        assert group.target_names == ['cell-0007']

    def test_conflicting_evidence_falls_back_to_two_controls(self):
        report = CellTrace().resolve_aliases(
            {'cell-7': 'A', 'cell-0007': 'B'})
        group = report.groups[0]
        assert group.status == 'conflict'
        assert not group.merged
        assert group.target_names == ['cell-7', 'cell-0007']
        assert report.canonical_evidence() == {
            'cell-7': 'A', 'cell-0007': 'B'}

    def test_errors_rekey_to_template_alias_names(self):
        submission = {'rows-0007.name': 'Alpha', 'rows-0007.score': 'bad'}
        trace = CellTrace()
        trace.decode(submission)
        template = (
            '<form>'
            '<input name="rows-7.name">'
            '<input name="rows-7.score">'
            '</form>')
        errors = {'rows-0007.score': 'Not an integer'}
        template_errors = trace.errors_for_template(errors, template)
        assert template_errors == {'rows-7.score': 'Not an integer'}
        template_defaults = trace.defaults_for_template(submission, template)
        html = htmlfill.render(
            template, defaults=template_defaults, errors=template_errors)
        assert control_has_error(html, 'rows-7.score')
        assert not control_has_error(html, 'rows-7.name')
        name_tag = control_tag(html, 'rows-7.name')
        assert 'value="Alpha"' in name_tag
        score_tag = control_tag(html, 'rows-7.score')
        assert 'value="bad"' in score_tag

    def test_htmlfill_trace_hook_resolves_alias_lookup(self):
        submission = {'rows-0007.score': 'bad'}
        trace = CellTrace()
        trace.decode(submission)
        template = '<form><input name="rows-7.score"></form>'
        html = htmlfill.render(
            template, defaults=submission,
            errors={'rows-0007.score': 'Bad'}, cell_trace=trace)
        assert control_has_error(html, 'rows-7.score')
        assert 'value="bad"' in control_tag(html, 'rows-7.score')
        assert '<!-- for: rows-0007.score -->' in html

    def test_conflict_alias_renders_two_red_controls(self):
        template = (
            '<form>'
            '<input name="cell-7" value="">'
            '<input name="cell-0007" value="">'
            '</form>')
        trace = CellTrace()
        report = trace.resolve_aliases(
            {'cell-7': 'A', 'cell-0007': 'B'},
            prefer_names=extract_field_names(template))
        targets = report.error_targets(
            {'cell-7': 'Conflict', 'cell-0007': 'Conflict'})
        assert set(targets) == {'cell-7', 'cell-0007'}
        html = htmlfill.render(template, defaults={'cell-7': 'A',
                                                  'cell-0007': 'B'},
                               errors=targets)
        assert control_has_error(html, 'cell-7')
        assert control_has_error(html, 'cell-0007')


class TestVersionedLedger:

    def setup_method(self):
        self.ledger = CellLedger(secret='test-secret')
        self.ledger.seed_from_submission({
            'rows-0007.name': 'Original',
            'rows-0007.score': '1',
        })
        self.key = ('rows', 7)
        self.original = self.ledger.get(self.key)

    def test_signed_correction_updates_its_version(self):
        correction = Correction(
            op='update', key=self.key, version=1,
            identity=self.original.identity,
            values={'rows-0007.score': '42'})
        self.ledger.sign(correction)
        result = self.ledger.apply(correction)
        assert result.applied
        assert result.reason == 'applied'
        assert self.ledger.get(self.key).values['rows-0007.score'] == '42'
        assert self.ledger.op_counts()['update'] == 1

    def test_concurrent_same_number_insert_is_a_new_generation(self):
        insert = Correction(
            op='add', key=self.key, identity='page-b-entry', version=1,
            values={'rows-0007.name': 'From page B',
                    'rows-0007.score': '5'})
        result = self.ledger.apply(insert)
        assert result.applied
        current = self.ledger.get(self.key)
        assert current.identity == 'page-b-entry'
        assert current.values['rows-0007.name'] == 'From page B'
        assert len(self.ledger.generations[self.key]) == 2

    def test_stale_signed_correction_never_touches_new_entry(self):
        self.ledger.apply(Correction(
            op='add', key=self.key, identity='page-b-entry', version=1,
            values={'rows-0007.name': 'From page B',
                    'rows-0007.score': '5'}))
        stale = Correction(
            op='update', key=self.key, version=1,
            identity=self.original.identity,
            values={'rows-0007.score': 'EVIL'})
        result = self.ledger.apply(stale)
        assert not result.applied
        assert result.reason == 'identity_conflict'
        current = self.ledger.get(self.key)
        assert current.identity == 'page-b-entry'
        assert current.values['rows-0007.score'] == '5'
        assert current.values['rows-0007.name'] == 'From page B'

    def test_stale_correction_strict_mode_raises(self):
        stale = Correction(
            op='update', key=self.key, version=999,
            values={'rows-0007.score': 'x'})
        with pytest.raises(CorrectionConflict) as exc:
            self.ledger.apply(stale, strict=True)
        assert exc.value.reason == 'version_conflict'

    def test_apply_signed_routes_to_archived_revision(self):
        self.ledger.apply(Correction(
            op='add', key=self.key, identity='page-b-entry', version=1,
            values={'rows-0007.score': '5'}))
        signed_fix = Correction(
            op='update', key=self.key, version=1,
            identity=self.original.identity,
            values={'rows-0007.score': 'SIGNED-FIX'})
        result = self.ledger.apply(signed_fix, on_conflict='apply_signed')
        assert result.applied
        assert result.entry.identity == self.original.identity
        assert result.entry.values['rows-0007.score'] == 'SIGNED-FIX'
        assert self.ledger.get(self.key).identity == 'page-b-entry'
        assert self.ledger.get(self.key).values['rows-0007.score'] == '5'

    def test_bad_signature_rejected(self):
        correction = Correction(
            op='update', key=self.key, version=1,
            identity=self.original.identity,
            values={'rows-0007.score': '42'})
        self.ledger.sign(correction)
        correction.values['rows-0007.score'] = 'tampered'
        result = self.ledger.apply(correction)
        assert not result.applied
        assert result.reason == 'bad_signature'
        assert self.ledger.get(self.key).values['rows-0007.score'] == '1'

    def test_mapping_input_is_accepted(self):
        result = self.ledger.apply({
            'op': 'update', 'key': list(self.key), 'version': 1,
            'identity': self.original.identity,
            'values': {'rows-0007.score': '7'}})
        assert result.applied

    def test_add_delete_reopen_are_distinguishable(self):
        ledger = CellLedger()
        added = ledger.apply(Correction(
            op='add', key=('grid', 3), values={'grid-3': 'a'}))
        assert added.applied and added.event['op'] == 'add'
        deleted = ledger.apply(Correction(
            op='delete', key=('grid', 3), version=1))
        assert deleted.applied and deleted.event['op'] == 'delete'
        reopened = ledger.apply(Correction(
            op='reopen', key=('grid', 3), values={'grid-3': 'b'}))
        assert reopened.applied
        assert reopened.event['op'] == 'reopen'
        assert reopened.entry.created_op == 'reopen'
        assert [event['op'] for event in ledger.events
                if event['applied']] == ['add', 'delete', 'reopen']

    def test_reopen_unknown_slot_is_rejected_without_empty_marker(self):
        ledger = CellLedger()
        result = ledger.apply(Correction(op='reopen', key=('grid', 9)))
        assert not result.applied
        assert result.reason == 'missing_cell'

    def test_marked_empty_slot_can_be_reopened(self):
        ledger = CellLedger()
        ledger.mark_slot_empty(('grid', 10))
        result = ledger.apply(Correction(
            op='reopen', key=('grid', 10), values={'grid-10': 'new'}))
        assert result.applied and result.event['op'] == 'reopen'

    def test_reopen_present_slot_rejected(self):
        ledger = CellLedger()
        ledger.apply(Correction(op='add', key=('grid', 3)))
        result = ledger.apply(Correction(op='reopen', key=('grid', 3)))
        assert not result.applied
        assert result.reason == 'slot_occupied'

    def test_snapshot_reflects_current_generation_only(self):
        self.ledger.apply(Correction(
            op='add', key=self.key, identity='new-gen',
            values={'rows-0007.name': 'New', 'rows-0007.score': '2'}))
        snapshot = self.ledger.snapshot()
        assert snapshot == {'rows-0007.name': 'New',
                            'rows-0007.score': '2'}


class TestMemoryAndScale:

    def test_million_position_with_ten_items_under_8_mib(self):
        submission = {
            'inspect-%d.name' % (1_000_000 + index): 'v%d' % index
            for index in range(10)}
        tracemalloc.start()
        try:
            trace = CellTrace(memory_limit=MEMORY_LIMIT_8_MIB)
            nested = trace.decode(submission)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(nested['inspect']) == 10
        assert peak < MEMORY_LIMIT_8_MIB
        assert trace.estimated_memory() < MEMORY_LIMIT_8_MIB
        for list_map in trace.list_maps.values():
            assert len(list_map.compact_order) <= 10

    def test_memory_limit_guard_raises_for_tiny_budget(self):
        submission = {'grid-%d.name' % (1_000_000 + i): 'x'
                      for i in range(10)}
        trace = CellTrace(memory_limit=1024)
        with pytest.raises(CellMemoryLimitExceeded):
            trace.decode(submission)

    def test_validation_calls_do_not_grow_with_physical_position(self):
        calls = {'name': 0, 'other': 0}

        class CountingName(FancyValidator):
            def _validate_python(self, value, state):
                calls['name'] += 1
                if value == 'BAD':
                    raise Invalid('name bad', value, state)

        class CountingOther(FancyValidator):
            def _validate_python(self, value, state):
                calls['other'] += 1

        class CountingRow(Schema):
            name = CountingName()
            other = CountingOther()

        class CountingForm(Schema):
            rows = ForEach(CountingRow())

        positions = [1_000_000 + index * 999 for index in range(10)]
        submission = {}
        for index, position in enumerate(positions):
            submission['rows-%d.name' % position] = (
                'BAD' if index == 7 else 'ok')
            submission['rows-%d.other' % position] = 'x'
        schema = CountingForm()
        for _run in range(10):
            calls['name'] = 0
            calls['other'] = 0
            trace = CellTrace().decode(submission)
            with pytest.raises(Invalid):
                schema.to_python(trace)
            assert calls['name'] == 10
            assert calls['other'] == 10
        bad_position = positions[7]
        trace = CellTrace()
        nested = trace.decode(submission)
        with pytest.raises(Invalid) as exc_info:
            schema.to_python(nested)
        flat = trace.translate_errors(exc_info.value)
        assert list(flat) == ['rows-%d.name' % bad_position]


class TestBackwardCompatibility:

    def test_plain_decode_still_compacts_and_ignores_gaps(self):
        assert variable_decode({'a-0': 'a', 'a-5': 'b'}) == {
            'a': ['a', 'b']}
        assert variable_decode(
            {'a_0': 'a', 'a_2': 'b'}, list_char='_') == {'a': ['a', 'b']}

    def test_plain_encode_unchanged(self):
        assert variable_encode({'a': ['a', 'b']}) == {
            'a--repetitions': '2', 'a-0': 'a', 'a-1': 'b'}

    def test_default_unpack_errors_is_compact_tree(self):
        schema = make_form_schema()()
        with pytest.raises(Invalid) as exc_info:
            schema.to_python(variable_decode(PHYSICAL_SUBMISSION))
        assert exc_info.value.unpack_errors(
            encode_variables=True) == {'rows-1.score':
                                       'Please enter an integer value'}

    def test_plain_htmlfill_behavior_unchanged(self):
        html = htmlfill.render(
            '<input type="text" name="name" value="old">',
            {'name': 'new'}, {'name': 'required'})
        assert 'value="new"' in html
        assert control_has_error(html, 'name')

    def test_package_exports_and_alias_modules(self):
        import formencode
        assert formencode.CellTrace is CellTrace
        assert formencode.CellLedger is CellLedger
        assert formencode.CellMap is CellTrace
        assert formencode.CellRegistry is CellLedger
        assert formencode.decode_cells is decode_with_trace
        assert formencode.MEMORY_LIMIT_8_MIB == 8 * 1024 * 1024
        alias_modules = (
            'formencode.celltrace', 'formencode.cell_trace',
            'formencode.gridtrace', 'formencode.cells',
            'formencode.positionmap', 'formencode.grid',
            'formencode.cellmap', 'formencode.cell_position',
            'formencode.positiontrace',
        )
        for module_name in alias_modules:
            module = __import__(module_name, fromlist=['CellTrace'])
            assert module.CellTrace is CellTrace
            assert module.CellLedger is CellLedger

    def test_extract_field_names_handles_quote_styles(self):
        html = (
            '<input name="a-0" type="text">'
            "<input name='b-0'>"
            '<input name=c-0>'
            '<textarea name="d-0"></textarea>')
        assert extract_field_names(html) == ['a-0', 'b-0', 'c-0', 'd-0']
