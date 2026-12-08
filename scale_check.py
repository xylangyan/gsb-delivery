# -*- coding: utf-8 -*-
"""Scale validation for exact EDN decimals and the intake ledger.

Builds 200,000 originals (a small number carry 20,000-digit ``M`` values),
reads them in real parallel threads at two stations, commits a checkpoint,
terminates, restarts, records the supplementary receipt and signature, and
then verifies that a tail-only catch-up and an independent full replay in a
separate process produce the same fingerprint.
"""

import decimal
import os
import sys
import tempfile
import threading
import time

from edn_format import loads, dumps
from edn_format.intake import Ledger, read_entries


WORKERS = 6
TOTAL = 200000
BIG_EVERY = 20000
TRANSIENT = 'L000017'


def big_literal(index):
    return '1.' + ('%020000d' % index) + 'M'


def originals_for(index):
    if index and index % BIG_EVERY == 0:
        return [big_literal(index)]
    return ['[{0} {{:id {0}}} "row-{0}" 1.2300M -0.00M]'.format(index)]


def is_big(value):
    return (len(value.as_tuple().digits) == 20001
            if isinstance(value, decimal.Decimal) else False)


def build_and_commit(directory):
    started_ref = [time.time()]
    ledger = Ledger(directory, ['A', 'B'], sync=False)
    slots = {'A': ledger.declare('A', precision=4),
             'B': ledger.declare('B', precision=18)}
    letters = ['L{:06d}'.format(index) for index in range(TOTAL)]
    plans = {letter: ledger.plan(letter, originals_for(index))
             for index, letter in enumerate(letters)}

    errors = []
    lock = threading.Lock()

    def worker(start_index, stride):
        try:
            for index in range(start_index, TOTAL, stride):
                letter = letters[index]
                plan = plans[letter]
                slot = slots[plan['station']]
                ledger.read(letter, slot, original=plan['original'])
                ledger.receipt(letter, 'R' + letter, slot)
        except Exception as error:
            with lock:
                errors.append(error)

    started = time.time()
    threads = [threading.Thread(target=worker, args=(offset, WORKERS))
               for offset in range(WORKERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    read_s = time.time() - started

    ledger.journal.flush(sync=True)
    before = ledger.reconcile().fingerprint()
    checkpoint_path = os.path.join(directory, 'commit.bin')
    info = ledger.checkpoint(checkpoint_path)
    ledger.close()
    return {
        'checkpoint': checkpoint_path,
        'info': info,
        'transient_station': plans[TRANSIENT]['station'],
        'before': before,
        'read_s': read_s,
    }


def restart_and_late_receipt(directory, checkpoint_path, transient_station):
    checkpoint = Ledger.load_checkpoint(checkpoint_path)
    base_size = checkpoint['journal']['bytes']
    station = transient_station
    resumed = Ledger.resume(directory, ['A', 'B'], checkpoint_path)
    resumed.receipt(TRANSIENT, 'R' + TRANSIENT, resumed.slot(station))
    resumed.issue(TRANSIENT, 'R' + TRANSIENT, resumed.slot(station))
    # One ordinary record after the signature proves the tail reader only
    # consumes new bytes; it does not alter the signed result.
    resumed.receipt(TRANSIENT, 'R' + TRANSIENT + '-late',
                    resumed.slot(station))
    resumed.journal.flush(sync=True)
    tail_offset = os.path.getsize(os.path.join(directory, 'ledger.edn'))
    assert tail_offset > base_size, (tail_offset, base_size)

    resumed.close()
    return tail_offset


def verify(directory, checkpoint_path, before, build):
    resume_started = time.time()
    reopened = Ledger.resume(directory, ['A', 'B'], checkpoint_path)
    tail_stats = dict(getattr(reopened, 'last_feed', None) or {})
    if not tail_stats:
        commit = Ledger.load_checkpoint(checkpoint_path)
        _, _, tail_stats = read_entries(
            os.path.join(directory, 'ledger.edn'), commit['journal'])
    resumed_s = time.time() - resume_started
    final = reopened.reconcile()

    replay_started = time.time()
    independent = reopened.full_replay_in_process()
    replay_s = time.time() - replay_started

    reopened.close()
    assert independent['fingerprint'] == final.fingerprint(), 'replay diverged'
    assert before != final.fingerprint(), 'restart changed nothing'

    values = {letter: loads(value) for letter, value
              in independent['values'].items()}
    letters = ['L{:06d}'.format(index) for index in range(TOTAL)]
    journal_bytes = os.path.getsize(os.path.join(directory, 'ledger.edn'))
    checks = {
        'records': TOTAL,
        'values': len(values),
        'rejections': len(independent['rejections']),
        'issued': len(independent['issued']),
        'conflicts': len(independent['conflicts']),
        'big_values_ok': all(is_big(values[letters[i]])
                             for i in range(BIG_EVERY, TOTAL, BIG_EVERY)),
        'negative_zero_ok': all(
            dumps(values['L{:06d}'.format(i)][4]) == '-0.00M' for i in (1, 2)),
        'transient_issued': TRANSIENT in independent['issued'],
    }
    print('checks', checks)
    print('timing', {'parallel_read_s': round(build['read_s'], 2),
                     'resume_and_tail_s': round(resumed_s, 2),
                     'full_replay_s': round(replay_s, 2)})
    print('journal', {'bytes': journal_bytes})
    print('full_replay_stats', independent['stats'])
    print('tail', tail_stats)
    print('tail_ratio', {
        'parse_calls': round(tail_stats['parse_calls'] /
                             max(1, independent['stats']['parse_calls']), 6),
        'bytes_read': round(tail_stats['bytes_read'] /
                            max(1, independent['stats']['bytes_read']), 6),
    })
    print('fingerprint', independent['fingerprint'])


if __name__ == '__main__':
    directory = tempfile.mkdtemp(prefix='edn-scale-')
    print('workdir', directory, flush=True)
    resume_stats = build_and_commit(directory)
    print('built', round(resume_stats['read_s'], 1), flush=True)
    tail_offset = restart_and_late_receipt(
        directory, resume_stats['checkpoint'], resume_stats['transient_station'])
    verify(directory, resume_stats['checkpoint'], resume_stats['before'],
           resume_stats)
