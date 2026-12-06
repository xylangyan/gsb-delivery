# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

from tabulator import Stream, Page, PageReceipt


VOLUME = [['表头'], ['A'], ['B'], ['值班注记'], ['C'], ['底账']]
NOTE_ROW_NUMBER = 4
LEDGER_ROW_NUMBER = 6
EXPECTED_EXTENDED = [
    (2, ['表头'], ['A']),
    (3, ['表头'], ['B']),
    (5, ['表头'], ['C']),
]
SKIP_ROWS = [-1, NOTE_ROW_NUMBER]


class RestartableCountingSource(object):
    """Callable inline source: every (re)open builds a fresh counted iterator."""

    def __init__(self, rows):
        self.rows = [list(row) for row in rows]
        self.factory_calls = 0
        self.row_pulls = 0

    def __call__(self):
        self.factory_calls += 1
        for row in self.rows:
            self.row_pulls += 1
            yield list(row)


def forward_only_source(rows, counter):
    for row in rows:
        counter['pulls'] += 1
        yield list(row)


def test_gsb60151_prompt_scenario_page_confirm_reclaim_and_reset():
    source = RestartableCountingSource(VOLUME)
    stream = Stream(source, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()
    assert stream.round_id == 1

    # First page claims A and B; identities are the rows actually output.
    page = stream.read_page(limit=2)
    assert isinstance(page, Page)
    assert isinstance(page, PageReceipt)
    assert list(page) == [['A'], ['B']]
    assert [identity[0] for identity in page.extended_rows] == [2, 3]
    assert source.row_pulls == 4

    # Confirm only the contiguous prefix (A), using the delivered row identity.
    page.confirm(page[0])
    assert page.confirmed_count == 1
    assert stream.pending_rows == []

    # Put the page away: the unconfirmed B stays available for re-claim.
    page.close()
    assert [identity[0] for identity in stream.pending_rows] == [3]
    assert source.row_pulls == 4

    # Second claim is a single entry: first B (from the held page, no source read).
    assert stream.read(limit=1) == [['B']]
    assert source.row_pulls == 4

    # Then the iteration entry continues the round and yields C.
    assert list(stream.iter()) == [['C']]

    # The negative tail conclusion and the positive note skip are both recorded.
    trace = stream.processing_trace
    assert any(
        event['event'] == 'tail_skip' and
        event['row_number'] == LEDGER_ROW_NUMBER and
        event['negative_index'] == -1
        for event in trace)
    assert any(
        event['event'] == 'row_skipped' and
        event['row_number'] == NOTE_ROW_NUMBER and
        event['reason'] == 'skip_rows_number:4'
        for event in trace)
    assert [event['row_number'] for event in trace if event['event'] == 'output'] == [2, 3, 5]

    # Round one read the whole source exactly once; reclaim added no reads.
    assert source.factory_calls == 1
    assert source.row_pulls == 6

    # A restartable source reinterprets samples/headers/row numbers/quota.
    stream.reset()
    assert stream.round_id == 2
    assert stream.pending_rows == []
    assert source.factory_calls == 2

    # A late/wrong B confirmation from the earlier round must not skip row 3.
    old_b_identity = page.extended_rows[1]
    page.confirm(old_b_identity)
    stream.confirm(page, ['B'])
    stream.ack(page, old_b_identity)
    assert len(stream.stale_confirmations) == 3

    # Whole-volume normal output after reset, with the real original row numbers.
    assert stream.read() == [['A'], ['B'], ['C']]
    stream.reset()
    assert stream.read(extended=True) == EXPECTED_EXTENDED

    # Stale page close must not inject old rows into the new round's queue.
    page.close()
    assert stream.pending_rows == []
    stream.close()


def test_gsb60151_repeated_read_pages_never_lose_prefetched_rows():
    configs = [
        {'skip_rows': SKIP_ROWS},
        {'skip_rows': [-1]},
        {'skip_rows': [-2]},
        {'skip_rows': [-1, -2, NOTE_ROW_NUMBER]},
        {'skip_rows': [NOTE_ROW_NUMBER]},
        {'skip_rows': []},
    ]
    for config in configs:
        reference = Stream(VOLUME, headers=1, sample_size=2, **config)
        reference.open()
        expected = reference.read(extended=True)
        reference.close()

        for page_size in (1, 2, 3, 5):
            stream = Stream(VOLUME, headers=1, sample_size=2, **config)
            stream.open()
            collected = []
            while True:
                batch = stream.read(extended=True, limit=page_size)
                if not batch:
                    break
                collected.extend(batch)
            stream.close()
            assert collected == expected, (config, page_size, collected, expected)


def test_gsb60151_forward_only_source_reclaim_reads_no_more_source():
    counter = {'pulls': 0}
    one_shot = forward_only_source(VOLUME, counter)

    # A callable that always hands back the same forward-only iterator:
    # the source cannot be rewound and re-read from the start.
    def source():
        return one_shot

    stream = Stream(source, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()

    page = stream.read_page(limit=2)
    assert list(page) == [['A'], ['B']]
    pulls_after_claim = counter['pulls']
    assert pulls_after_claim == 4

    page.confirm(['A'])
    page.close()

    # Re-claiming B is served from the held page memory.
    assert stream.read(limit=1) == [['B']]
    assert counter['pulls'] == pulls_after_claim

    # Continuing the iterator reads the remaining source rows once.
    assert list(stream.iter(extended=True)) == [
        (5, ['表头'], ['C'])]
    assert counter['pulls'] == len(VOLUME)
    stream.close()


def test_gsb60151_offset_and_limit_count_once_per_round():
    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS,
                    offset_rows=1, limit_rows=2)
    stream.open()
    assert stream.read() == [['B'], ['C']]
    output_numbers = [
        event['row_number']
        for event in stream.processing_trace
        if event['event'] == 'output']
    assert output_numbers == [3, 5]
    stream.close()

    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS,
                    offset_rows=1, limit_rows=1)
    stream.open()
    assert stream.read(limit=1) == [['B']]
    assert stream.read(limit=1) == []
    stream.close()


def test_gsb60151_page_aliases_receipt_and_single_entry():
    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()

    page = stream.claim_page(limit=2, extended=True)
    assert isinstance(page, Page)
    assert page[0] == (2, ['表头'], ['A'])

    # Confirm the contiguous prefix (A) through the Page alias.
    page.ack(page[0])
    assert page.confirmed_count == 1

    # Credentialed re-claim serves the unconfirmed B from page memory.
    assert stream.read(limit=1, receipt=page, extended=True) == [
        (3, ['表头'], ['B'])]

    # The Stream-level alias confirms the next prefix row as well.
    stream.ack(page, page[1])
    assert page.confirmed_count == 2

    # The single-entry helper and iterator entry share the round pipeline;
    # the engine itself still has C after the two claimed page rows.
    assert stream.read_one() == ['C']
    assert list(stream.iter()) == []
    stream.close()


def test_gsb60151_page_context_manager_and_as_page_read():
    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()
    with stream.read_page(limit=2) as page:
        page.confirm(page[0])
    assert stream.pending_rows == [(3, ['表头'], ['B'])]
    assert stream.read(limit=1) == [['B']]
    assert list(stream.iter()) == [['C']]
    stream.close()

    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()
    page = stream.read(limit=2, as_page=True)
    assert isinstance(page, Page)
    assert list(page) == [['A'], ['B']]
    stream.close()


def test_gsb60151_next_entry_and_stream_page_helpers():
    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()
    page = stream.read_page(limit=2)
    page.confirm_count(1)
    assert stream.reclaim(page) == [['B']]
    assert stream.close_page(page) is page
    assert stream.pending_rows == [(3, ['表头'], ['B'])]

    assert next(stream) == ['B']
    assert next(stream) == ['C']
    try:
        next(stream)
        raise AssertionError('expected StopIteration at end of round')
    except StopIteration:
        pass
    stream.close()


def test_gsb60151_confirmation_requires_delivered_output_identity():
    stream = Stream(VOLUME, headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()
    page = stream.read_page(limit=2)

    # The duty note (original row 4) was prefetched into the negative-tail
    # buffer but never handed out as a page row; it cannot confirm anything.
    page.confirm((NOTE_ROW_NUMBER, ['表头'], ['值班注记']))
    page.confirm((NOTE_ROW_NUMBER, None, ['值班注记']))
    assert page.confirmed_count == 0

    # Only the identities actually output by this round advance the prefix.
    page.confirm(page.extended_rows[0])
    assert page.confirmed_count == 1
    page.close()
    assert stream.read(limit=1) == [['B']]
    assert list(stream.iter()) == [['C']]
    stream.close()


def test_gsb60151_csv_file_flow_and_reset(tmp_path):
    path = tmp_path / 'volume.csv'
    path.write_text('表头\nA\nB\n值班注记\nC\n底账\n', encoding='utf-8')

    stream = Stream(str(path), headers=1, sample_size=2, skip_rows=SKIP_ROWS)
    stream.open()
    page = stream.read_page(limit=2, extended=True)
    assert [identity[0] for identity in page.extended_rows] == [2, 3]
    page.confirm(page[0])
    page.close()
    assert stream.read(limit=1, extended=True) == [(3, ['表头'], ['B'])]
    assert list(stream.iter(extended=True)) == [(5, ['表头'], ['C'])]

    stream.reset()
    assert stream.read(extended=True) == EXPECTED_EXTENDED
    stream.close()
