"""Recoverable intake: tickets, receipts, cancellation and crash recovery."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

import portalocker
from portalocker import intake as intake_module


def _store(tmp_path: pathlib.Path) -> portalocker.Intake:
    return portalocker.Intake(tmp_path / 'store')


def test_begin_submit_fetch_round_trip(tmp_path: pathlib.Path) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'id,value\n1,spam\n')
    store = _store(tmp_path)

    ticket = store.begin(original, work_order='A17')
    status = ticket.status()
    assert status.state is portalocker.TicketState.STAGED
    assert status.receipt is None
    assert status.staged is True
    assert store.result('A17') is None

    receipt = ticket.submit()
    assert receipt.work_order == 'A17'
    assert receipt.work_orders == ('A17',)
    assert receipt.size == len(b'id,value\n1,spam\n')
    assert store.status('A17').state is portalocker.TicketState.RECEIVED

    received = store.fetch(receipt.receipt_id)
    assert received.content == b'id,value\n1,spam\n'
    assert received.data == received.content
    assert received.receipt == receipt
    assert received.receipt_id == receipt.receipt_id
    assert received.work_order == 'A17'
    assert store.result('A17') == received
    assert store.lookup('A17') == received
    assert store.fetch_work_order('A17') == received
    assert store.fetch('A17') == received
    assert store.receipt(receipt.receipt_id) == receipt
    assert store.receipts() == (receipt,)


def test_allocate_is_independent_and_monotonic(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    numbers = [store.allocate() for _ in range(4)]
    assert len(set(numbers)) == 4
    assert numbers == sorted(numbers)

    reopened = portalocker.Intake(store.root)
    assert reopened.allocate() > numbers[-1]
    assert reopened.new_work_order() > numbers[-1]


def test_begin_without_number_allocates_one(tmp_path: pathlib.Path) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    first = store.begin(original)
    second = store.scan(original)
    assert first.work_order != second.work_order
    assert first.status().state is portalocker.TicketState.STAGED
    assert second.status().state is portalocker.TicketState.STAGED


def test_two_hard_links_share_one_receipt(tmp_path: pathlib.Path) -> None:
    original = tmp_path / 'in.csv'
    alias = tmp_path / 'repair.csv'
    original.write_bytes(b'one original')
    os.link(original, alias)
    store = _store(tmp_path)

    first = portalocker.IntakeTicket(store, 'A17')
    second = portalocker.IntakeTicket(store, 'B31')
    first.begin(original)
    second.begin(alias)
    first_receipt = first.submit()
    second_receipt = second.submit()

    assert second_receipt.receipt_id == first_receipt.receipt_id
    assert second_receipt.work_orders == ('A17', 'B31')
    assert len(store.receipts()) == 1
    assert store.status('B31').receipt == second_receipt


def test_same_name_swapped_file_gets_its_own_receipt(
    tmp_path: pathlib.Path,
) -> None:
    incoming = tmp_path / 'in'
    incoming.mkdir()
    original = incoming / 'a.csv'
    original.write_bytes(b'identical bytes')
    store = _store(tmp_path)

    old_ticket = portalocker.IntakeTicket(store, 'A17')
    old_ticket.begin(original)
    old_inode = old_ticket.status().inode

    replacement = incoming / '.replacement'
    replacement.write_bytes(b'identical bytes')
    os.replace(replacement, original)

    new_ticket = portalocker.IntakeTicket(store, 'A18')
    new_ticket.begin(original)
    assert new_ticket.status().inode != old_inode
    assert new_ticket.status().state is portalocker.TicketState.STAGED
    assert store.result('A18') is None

    old_receipt = old_ticket.submit()
    new_receipt = new_ticket.submit()
    assert old_receipt.receipt_id != new_receipt.receipt_id
    assert store.fetch(old_receipt.receipt_id).content == b'identical bytes'
    assert store.fetch(new_receipt.receipt_id).content == b'identical bytes'
    assert len(store.receipts()) == 2


def test_cancelled_ticket_never_blocks_hard_link_sibling(
    tmp_path: pathlib.Path,
) -> None:
    incoming = tmp_path / 'in'
    repair = tmp_path / 'repair'
    incoming.mkdir()
    repair.mkdir()
    old_original = incoming / 'a.csv'
    old_original.write_bytes(b'old original')
    os.link(old_original, repair / 'a.csv')
    store = _store(tmp_path)

    a17 = portalocker.IntakeTicket(store, 'A17')
    a17.begin(old_original)
    assert a17.status().state is portalocker.TicketState.STAGED

    replacement = incoming / '.new'
    replacement.write_bytes(b'old original')
    os.replace(replacement, old_original)
    a18 = portalocker.IntakeTicket(store, 'A18')
    a18.begin(old_original)

    cancelled = a17.cancel()
    assert cancelled.state is portalocker.TicketState.CANCELLED
    assert cancelled.cancelled is True
    assert a17.cancel().state is portalocker.TicketState.CANCELLED
    with pytest.raises(portalocker.TicketCancelled) as submit_error:
        a17.submit()
    assert submit_error.value.work_order == 'A17'
    with pytest.raises(portalocker.TicketCancelled):
        a17.retry()
    with pytest.raises(portalocker.TicketCancelled):
        store.submit('A17')
    with pytest.raises(portalocker.TicketCancelled):
        store.retry('A17')

    b31 = portalocker.IntakeTicket(store, 'B31')
    b31.begin(repair / 'a.csv')
    b31_receipt = b31.submit()
    assert b31.status().state is portalocker.TicketState.RECEIVED
    assert store.result('A18') is None
    assert a18.status().pending is True

    a18_receipt = a18.submit()
    assert a18_receipt.receipt_id != b31_receipt.receipt_id
    assert store.fetch(b31_receipt.receipt_id).content == b'old original'
    assert store.fetch(a18_receipt.receipt_id).content == b'old original'
    assert [r.work_orders for r in store.receipts()] == [
        ('B31',),
        ('A18',),
    ]


def test_cancel_unknown_number_creates_tombstone(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    status = store.cancel('EARLY')
    assert status.state is portalocker.TicketState.CANCELLED
    assert status.receipt is None
    assert store.status('EARLY').state is portalocker.TicketState.CANCELLED
    with pytest.raises(portalocker.TicketCancelled):
        store.submit('EARLY', tmp_path / 'missing')


def test_cancel_after_receipt_keeps_receipt(tmp_path: pathlib.Path) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    receipt = store.submit('A17', original)
    status = store.cancel('A17')
    assert status.state is portalocker.TicketState.RECEIVED
    assert status.receipt == receipt
    assert store.cancel('A17').state is portalocker.TicketState.RECEIVED


def test_received_ticket_reopens_without_source(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    ticket = portalocker.IntakeTicket(store, 'W1')
    ticket.begin(original)
    receipt = ticket.submit()
    original.unlink()

    reopened = portalocker.IntakeTicket(store, 'W1')
    reopened.begin(original)
    assert reopened.status().receipt == receipt
    assert reopened.submit() == receipt
    assert reopened.retry() == receipt


def test_staged_ticket_restart_does_not_need_source(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    ticket = portalocker.IntakeTicket(store, 'W1')
    ticket.stage(original)
    original.unlink()

    restarted = portalocker.IntakeTicket(store, 'W1')
    restarted.begin(original)
    receipt = restarted.retry()
    assert store.fetch(receipt.receipt_id).content == b'payload'


def test_restart_with_another_inode_is_a_conflict(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    ticket = portalocker.IntakeTicket(store, 'W1')
    ticket.begin(original)

    replacement = tmp_path / 'other.csv'
    replacement.write_bytes(b'other')
    with pytest.raises(portalocker.TicketConflict):
        ticket.begin(replacement)
    with pytest.raises(portalocker.TicketConflict):
        portalocker.IntakeTicket(store, 'W1').submit(replacement)


def test_submit_needs_a_source_when_nothing_was_staged(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    with pytest.raises(portalocker.UnknownTicket):
        store.submit('MISSING')
    with pytest.raises(portalocker.UnknownTicket):
        store.retry('MISSING')
    with pytest.raises(portalocker.UnknownTicket):
        store.status('MISSING')


def test_unknown_receipt_and_invalid_identifiers(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    with pytest.raises(portalocker.UnknownReceipt):
        store.receipt('nope')
    with pytest.raises(portalocker.UnknownReceipt):
        store.receipt('')
    with pytest.raises(portalocker.UnknownReceipt):
        store.receipt('a/b')
    with pytest.raises(portalocker.UnknownReceipt):
        store.fetch('nope')
    with pytest.raises(portalocker.UnknownReceipt):
        store.fetch('missing/work-order')


@pytest.mark.parametrize(
    'work_order',
    ['', '../escape', 'has space', '/absolute', '.hidden'],
)
def test_invalid_work_order_is_rejected(
    tmp_path: pathlib.Path,
    work_order: str,
) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        portalocker.IntakeTicket(store, work_order)


def test_begin_on_cancelled_ticket_ignores_missing_source(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    store.cancel('W1')
    ticket = portalocker.IntakeTicket(store, 'W1')
    ticket.begin(tmp_path / 'does-not-exist')
    assert ticket.status().state is portalocker.TicketState.CANCELLED


def test_crash_after_object_before_receipt_is_completed(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'crash payload')
    store = _store(tmp_path)
    ticket = portalocker.IntakeTicket(store, 'B31')
    ticket.begin(original)
    record = store._read_record('B31')
    assert record is not None
    receipt = ticket._new_receipt(record)
    os.replace(
        store._staging_path('B31'),
        store._object_path(receipt.receipt_id),
    )

    status = store.status('B31')
    assert status.state is portalocker.TicketState.STAGED
    assert status.receipt is None
    assert store.result('B31') is None

    recovered = store.retry('B31')
    assert recovered.receipt_id == receipt.receipt_id
    assert store.fetch(recovered.receipt_id).content == b'crash payload'
    assert store.status('B31').state is portalocker.TicketState.RECEIVED


def test_crash_after_receipt_before_ticket_returns_original(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'crash payload')
    store = _store(tmp_path)
    ticket = portalocker.IntakeTicket(store, 'B31')
    ticket.begin(original)
    record = store._read_record('B31')
    assert record is not None
    receipt = ticket._new_receipt(record)
    os.replace(
        store._staging_path('B31'),
        store._object_path(receipt.receipt_id),
    )
    store._write_json(
        store._receipts / f'{receipt.receipt_id}.json',
        receipt.to_json(),
        replace=False,
    )

    status = store.status('B31')
    assert status.state is portalocker.TicketState.RECEIVED
    assert status.receipt == receipt
    recovered = store.retry('B31')
    assert recovered.receipt_id == receipt.receipt_id
    assert store.status('B31').receipt == receipt
    assert len(store.receipts()) == 1


def test_crash_after_staging_sidecar_is_recovered(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'staged payload')
    store = _store(tmp_path)
    staged = store._stage_source(original)
    store._write_json(
        store._staging_meta_path('B31'),
        staged.to_json(),
        replace=True,
    )
    os.replace(staged.path, store._staging_path('B31'))

    status = store.status('B31')
    assert status.state is portalocker.TicketState.STAGED
    receipt = store.retry('B31')
    assert store.fetch(receipt.receipt_id).content == b'staged payload'


def test_fetch_detects_a_corrupt_object(tmp_path: pathlib.Path) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    receipt = store.submit('W1', original)
    object_path = store._object_path(receipt.receipt_id)

    object_path.write_bytes(b'payload but longer')
    with pytest.raises(portalocker.IntakeError):
        store.fetch(receipt.receipt_id)

    object_path.write_bytes(b'payloaX')
    with pytest.raises(portalocker.IntakeError):
        store.fetch(receipt.receipt_id)


def test_malformed_records_are_reported(tmp_path: pathlib.Path) -> None:
    store = _store(tmp_path)
    receipt_path = store._receipts / 'broken.json'
    receipt_path.write_text('{not json', encoding='utf-8')
    with pytest.raises(portalocker.IntakeError):
        store.receipt('broken')

    receipt_path.write_text('[]', encoding='utf-8')
    with pytest.raises(portalocker.IntakeError):
        store.receipt('broken')

    receipt_path.write_text('{"receipt_id": "x"}', encoding='utf-8')
    with pytest.raises(portalocker.IntakeError):
        store.receipt('broken')

    ticket_path = store._ticket_path('W2')
    ticket_path.write_text('{"work_order": "W2"}', encoding='utf-8')
    with pytest.raises(portalocker.IntakeError):
        store.status('W2')

    ticket_path.write_text(
        '{"work_order": "W2", "state": "nonsense"}', encoding='utf-8'
    )
    with pytest.raises(portalocker.IntakeError):
        store.status('W2')


def test_staging_metadata_helpers_ignore_incomplete_sidecars(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    assert store._staged_from_json({}) is None
    assert store._staging_metadata('W1', (1, 2)) is None

    metadata = {
        'source': 'x',
        'device': 1,
        'inode': 2,
        'size': 3,
        'sha256': 'a' * 64,
    }
    store._write_json(
        store._staging_meta_path('W1'),
        metadata,
        replace=True,
    )
    assert store._staging_metadata('W1', (1, 2)) is not None
    assert store._staging_metadata('W1', (9, 9)) is None


def test_stage_metadata_is_reused_when_the_bytes_are_intact(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    staged = store._stage_source(original)
    store._write_json(
        store._staging_meta_path('W1'),
        staged.to_json(),
        replace=True,
    )
    os.replace(staged.path, store._staging_path('W1'))
    record = intake_module._TicketRecord(
        work_order='W1',
        state=portalocker.TicketState.PENDING,
        created_at='now',
        updated_at='now',
    )
    store._write_record(record)

    ticket = portalocker.IntakeTicket(store, 'W1')
    ticket.begin(original)
    assert ticket.status().state is portalocker.TicketState.STAGED
    assert store.fetch(ticket.submit().receipt_id).content == b'payload'


def test_identical_hard_links_do_not_conflict_after_restart(
    tmp_path: pathlib.Path,
) -> None:
    original = tmp_path / 'a.csv'
    alias = tmp_path / 'b.csv'
    original.write_bytes(b'payload')
    os.link(original, alias)
    store = _store(tmp_path)
    ticket = portalocker.IntakeTicket(store, 'W1')
    ticket.begin(original)
    ticket.begin(alias)
    assert ticket.status().state is portalocker.TicketState.STAGED


def test_receipt_lookup_rejects_a_recycled_identity(
    tmp_path: pathlib.Path,
) -> None:
    store = _store(tmp_path)
    receipt = portalocker.Receipt(
        receipt_id='r1',
        work_order='W1',
        work_orders=('W1',),
        device=1,
        inode=2,
        size=3,
        sha256='a' * 64,
        created_at='now',
    )
    mismatched_id = intake_module._receipt_id((9, 9), 3, 'a' * 64)
    store._write_json(
        store._receipts / f'{mismatched_id}.json',
        receipt.to_json(),
        replace=False,
    )
    with pytest.raises(portalocker.IntakeError):
        store._load_receipt_for_identity(
            (9, 9),
            sha256=receipt.sha256,
            size=receipt.size,
        )
    store._write_json(
        store._receipts / 'r1.json',
        receipt.to_json(),
        replace=False,
    )
    assert (
        store._load_receipt_for_identity(
            (1, 2),
            sha256='b' * 64,
            size=receipt.size,
        )
        is None
    )
    assert (
        store._load_receipt_for_identity(
            (1, 2),
            sha256=receipt.sha256,
            size=99,
        )
        is None
    )


def test_receipt_and_ticket_json_validation() -> None:
    with pytest.raises(portalocker.IntakeError):
        portalocker.Receipt.from_json({'receipt_id': 'r1'})
    record = intake_module._TicketRecord(
        work_order='W1',
        state=portalocker.TicketState.PENDING,
    )
    assert record.identity is None
    with pytest.raises(portalocker.IntakeError):
        intake_module._TicketRecord.from_json({})


def test_intake_repr_and_ticket_repr(tmp_path: pathlib.Path) -> None:
    store = _store(tmp_path)
    assert 'store' in repr(store)
    assert 'W1' in repr(portalocker.IntakeTicket(store, 'W1'))
    assert (
        portalocker.Receipt(
            receipt_id='r',
            work_order='W1',
            work_orders=('W1',),
            device=1,
            inode=2,
            size=3,
            sha256='a' * 64,
            created_at='now',
        ).cancelled
        is False
    )


def test_shared_state_between_processes(tmp_path: pathlib.Path) -> None:
    original = tmp_path / 'a.csv'
    original.write_bytes(b'payload')
    store = _store(tmp_path)
    store.allocate()
    script = (
        'import sys\n'
        'import portalocker\n'
        'store = portalocker.Intake(sys.argv[1])\n'
        'receipt = store.submit("W1", sys.argv[2])\n'
        'print(receipt.receipt_id)\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', script, str(store.root), str(original)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    receipt_id = result.stdout.strip()
    assert store.status('W1').receipt is not None
    assert store.fetch(receipt_id).content == b'payload'


def test_lock_acquire_still_returns_a_read_write_handle(
    tmp_path: pathlib.Path,
) -> None:
    binary_path = tmp_path / 'binary-lock'
    binary_path.write_bytes(b'old')
    binary_lock = portalocker.Lock(binary_path, mode='r+b', timeout=0)
    binary_handle = binary_lock.acquire()
    try:
        assert binary_handle.read() == b'old'
        binary_handle.seek(0)
        binary_handle.write(b'new')
        binary_handle.flush()
    finally:
        binary_lock.release()
    assert binary_path.read_bytes() == b'new'

    text_path = tmp_path / 'text-lock'
    text_path.write_text('old')
    text_lock = portalocker.Lock(text_path, mode='r+', timeout=0)
    text_handle = text_lock.acquire()
    try:
        assert text_handle.read() == 'old'
        text_handle.seek(0)
        text_handle.write('new')
        text_handle.flush()
    finally:
        text_lock.release()
    assert text_path.read_text() == 'new'


def test_default_lock_handle_can_write(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'default-lock'
    lock = portalocker.Lock(path, timeout=0)
    handle = lock.acquire()
    try:
        handle.write('written')
        handle.flush()
    finally:
        lock.release()
    assert path.read_text() == 'written'
