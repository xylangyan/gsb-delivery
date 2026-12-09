"""Store durability, ordering and bounded-memory tests."""
import json

import pytest

from pypyr.receiving import ReceivingError
from pypyr.receiving.model import Receipt
from pypyr.receiving.store import (ATTEMPT_FILE,
                                   RECEIPT_FILE,
                                   ReceiptStore)


def make_receipt(receipt_id, kind='completion', step='s', branch='A',
                 revision=1, **kwargs):
    """Build a receipt with sensible defaults."""
    return Receipt(receipt_id=receipt_id, work_order='W', step=step,
                   kind=kind, branch=branch, revision=revision, **kwargs)


def test_append_writes_one_physical_json_line(tmp_path):
    """A formal record is one durable line with an assigned sequence."""
    store = ReceiptStore(tmp_path)
    receipt = store.append(make_receipt('r1'))

    assert receipt.seq == 1
    assert receipt.written_at

    lines = tmp_path.joinpath(RECEIPT_FILE).read_text().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload['receipt_id'] == 'r1'
    assert payload['seq'] == 1


def test_sequence_is_monotonic_across_journals(tmp_path):
    """Formal and attempt records share one monotonic sequence."""
    store = ReceiptStore(tmp_path)
    first = store.append(make_receipt('r1'))
    attempt = store.record_attempt(make_receipt('a1', kind='attempt'))
    second = store.append(make_receipt('r2', step='s2'))

    assert first.seq == 1
    assert attempt.seq == 2
    assert second.seq == 3


def test_withdrawal_retires_group_at_its_revision(tmp_path):
    """A group withdrawal applies at its own revision and later."""
    store = ReceiptStore(tmp_path)
    store.append(make_receipt('r1', revision=1))
    store.append(make_receipt('wd1', kind='withdrawal', step='G',
                              branch='G', revision=2))

    assert store.evidence('W', 's', 'A', 1).is_done
    assert not store.evidence('W', 's', 'A', 2).is_done


def test_skip_is_newer_than_completion(tmp_path):
    """A later skip retires the earlier completion."""
    store = ReceiptStore(tmp_path)
    store.append(make_receipt('r1'))
    store.append(make_receipt('s1', kind='skip'))

    evidence = store.evidence('W', 's', 'A', 1)
    assert evidence.is_skipped
    assert not evidence.is_done


def test_skip_before_completion_does_not_block_done(tmp_path):
    """A completion newer than a skip settles the step."""
    store = ReceiptStore(tmp_path)
    store.append(make_receipt('s1', kind='skip'))
    store.append(make_receipt('r1'))

    evidence = store.evidence('W', 's', 'A', 1)
    assert evidence.is_done
    assert not evidence.is_skipped


def test_later_journal_write_becomes_the_live_completion(tmp_path):
    """A later journal write is the live completion for the identity."""
    store = ReceiptStore(tmp_path)
    store.append(make_receipt('r2', outcome='done'))
    store.append(make_receipt('r1', outcome='earlier'))
    # r1 arrives after r2 in the journal, so it is the newer record.
    assert store.evidence('W', 's', 'A', 1).completion.receipt_id == 'r1'


def test_corrupt_formal_line_fails_reopen(tmp_path):
    """A malformed physical line is a corrupt receipt, not silently skipped."""
    root = tmp_path
    store = ReceiptStore(root)
    store.append(make_receipt('r1'))

    with root.joinpath(RECEIPT_FILE).open('a') as file:
        file.write('{not json\n')

    with pytest.raises(ReceivingError, match='malformed'):
        ReceiptStore(root)


def test_corrupt_attempt_line_fails_reopen(tmp_path):
    """A malformed attempt line is likewise corrupt, not silently skipped."""
    root = tmp_path
    store = ReceiptStore(root)
    store.record_attempt(make_receipt('a1', kind='attempt'))

    with root.joinpath(ATTEMPT_FILE).open('a') as file:
        file.write('{"kind": "attempt"\n')

    with pytest.raises(ReceivingError, match='malformed'):
        ReceiptStore(root)


def test_attempt_replay_is_bounded(tmp_path):
    """Hot attempts stay capped while full history still counts."""
    root = tmp_path
    store = ReceiptStore(root, live_attempt_limit=2)
    for n in range(1, 6):
        store.record_attempt(make_receipt(f'a{n}', kind='attempt'))

    assert store.attempt_history_count == 5
    assert store.hot_attempt_count == 2

    reopened = ReceiptStore(root, live_attempt_limit=2)
    assert reopened.attempt_history_count == 5
    assert reopened.hot_attempt_count == 2
    hot_ids = [
        attempt.receipt_id
        for attempt in reopened.evidence('W', 's', 'A', 1).attempts
    ]
    assert hot_ids == ['a4', 'a5']


def test_attempts_not_retained_in_global_id_map(tmp_path):
    """Attempt history never grows the formal id index."""
    store = ReceiptStore(tmp_path, live_attempt_limit=1)
    for n in range(1, 51):
        store.record_attempt(make_receipt(f'a{n}', kind='attempt'))

    assert store.receipt_ids() == []


def test_peak_memory_independent_of_attempt_history(tmp_path):
    """At a constant active count, peak memory does not scale 10x."""
    import gc
    import tracemalloc

    store = ReceiptStore(tmp_path, live_attempt_limit=4)
    tracemalloc.start()
    for n in range(1, 501):
        store.record_attempt(make_receipt(f'a{n}', kind='attempt'))
        if n == 50:
            gc.collect()
            baseline = tracemalloc.get_traced_memory()[1]
        if n == 500:
            gc.collect()
            grown = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    # 10x attempt history must not cost 10x peak memory.
    assert grown < baseline * 10


def test_limit_validation(tmp_path):
    """The hot-attempt limit must be a non-negative integer."""
    from pypyr.receiving import SpecError

    with pytest.raises(SpecError):
        ReceiptStore(tmp_path, live_attempt_limit=-1)
    with pytest.raises(SpecError):
        ReceiptStore(tmp_path, live_attempt_limit=True)


def test_attempt_rejects_non_attempt_kind(tmp_path):
    """The attempt journal accepts attempts only."""
    from pypyr.receiving import SpecError

    store = ReceiptStore(tmp_path)
    with pytest.raises(SpecError, match='attempt'):
        store.record_attempt(make_receipt('r1', kind='completion'))
