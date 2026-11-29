#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# This code is distributed under the terms and conditions
# from the Apache License, Version 2.0
"""
Fork dispatch of a shared reference table (e.g. region codes for partitions).

The scheduler (parent) registers one dispatch record per partition; forked
workers claim read-only views of the pinned committed content.  The scenario
below uses IPC confirmations to control the ordering, so that the parent's
commit and the west partition's claim are each confirmed independently.
"""
import multiprocessing
import os
import queue
import threading
import unittest

import sqlitedict

FORK = multiprocessing.get_context('fork')

TIMEOUT = 30


def _east_main(record, inherited, messages, recheck):
    # The inherited writable dict must refuse cross-process use immediately.
    try:
        inherited['HZ']
        messages.put(('east_inherited', 'no error'))
        return
    except RuntimeError as exc:
        messages.put(('east_inherited', type(exc).__name__))
    # Closing the inherited object must not disturb the parent's database.
    inherited.close()

    view = record.claim()
    messages.put(('east_first', view['HZ'], 'NB' in view))

    # Keep the read-only dict open while the parent commits and dispatches
    # the next batch, then re-check: the pinned content must not change.
    recheck.wait()
    messages.put(('east_recheck', view['HZ'], 'NB' in view))

    # Simulate a stuck worker: never close, never exit on its own.  The
    # scheduler will time out, confirm the exit and cancel this dispatch.
    threading.Event().wait()


def _west_main(record, messages, release):
    # Already forked, but waits for the scheduler before its first claim.
    release.wait()
    view = record.claim()
    messages.put(('west_first', view['HZ'], 'NB' in view))
    view.close()
    messages.put(('west_closed',))


def _next_main(record, messages, committed, finish):
    # Confirms independently that the parent's commit completed.
    committed.wait()
    view = record.claim()
    messages.put(('next_first', view['HZ'], view['NB']))
    # Stay open until the previous batch has been released.
    finish.wait()
    messages.put(('next_recheck', view['HZ'], view['NB']))
    view.close()


class ForkDispatchTest(unittest.TestCase):

    def setUp(self):
        self.messages = FORK.Queue()
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.is_alive():
                child.terminate()
            child.join()

    def spawn(self, target, args):
        child = FORK.Process(target=target, args=args)
        child.start()
        self.children.append(child)
        return child

    def expect(self, tag, timeout=TIMEOUT):
        try:
            message = self.messages.get(timeout=timeout)
        except queue.Empty:
            self.fail('timed out waiting for %r from a worker' % tag)
        self.assertEqual(message[0], tag)
        return message[1:]

    def test_fork_dispatch(self):
        d = sqlitedict.SqliteDict()
        self.assertEqual(d.journal_mode, 'DELETE')
        d['HZ'] = '3301'
        d.commit()
        d['HZ'] = '330100'
        d['NB'] = '330200'  # not committed yet

        # Register the east and west dispatches: both share this batch's
        # committed content, stored as a single snapshot copy.
        east = d.register_dispatch('east')
        west = d.register_dispatch('west')
        self.assertEqual(east.snapshot_filename, west.snapshot_filename)
        self.assertTrue(os.path.exists(east.snapshot_filename))
        batch1_state = east.snapshot_filename + '.dispatch'

        committed = FORK.Event()
        recheck_east = FORK.Event()
        release_west = FORK.Event()
        finish_next = FORK.Event()

        east_child = self.spawn(_east_main, (east, d, self.messages, recheck_east))
        # West is dispatched now, but only claims once the scheduler releases it.
        west_child = self.spawn(_west_main, (west, self.messages, release_west))

        # The inherited writable dict raises a process-ownership error in the
        # child, and the child closing it leaves the parent's dict usable.
        self.assertEqual(self.expect('east_inherited'), ('RuntimeError',))
        self.assertEqual(d['HZ'], '330100')

        # East claims first and reads the pinned committed content.
        self.assertEqual(self.expect('east_first'), ('3301', False))

        # The parent commits; the IPC event confirms this step independently.
        d.commit()
        committed.set()

        # Dispatch the next batch: a fresh snapshot with the new values.
        nxt = d.register_dispatch('next')
        self.assertNotEqual(nxt.snapshot_filename, east.snapshot_filename)
        next_child = self.spawn(_next_main, (nxt, self.messages, committed, finish_next))
        self.assertEqual(self.expect('next_first'), ('330100', '330200'))

        # East's pinned view is unaffected by the commit and the next batch.
        recheck_east.set()
        self.assertEqual(self.expect('east_recheck'), ('3301', False))

        # The parent closes its own temp dict; the original file is cleaned
        # up, while the batches' snapshots live on.
        filename = d.filename
        d.close()
        self.assertFalse(os.path.exists(filename))
        self.assertTrue(os.path.exists(east.snapshot_filename))

        # East times out: the scheduler confirms the exit and cancels the
        # dispatch, then releases the queued west partition.
        east_child.join(timeout=2)
        self.assertTrue(east_child.is_alive())
        east_child.terminate()
        east_child.join()
        east.cancel()

        # Claiming with the cancelled east record fails loudly.
        with self.assertRaises(RuntimeError):
            east.claim()

        release_west.set()
        # West's first claim still sees the content pinned at registration.
        self.assertEqual(self.expect('west_first'), ('3301', False))
        self.expect('west_closed')
        west_child.join(TIMEOUT)
        self.assertEqual(west_child.exitcode, 0)

        # West was the last reader: this batch's reference data is released,
        # while the next batch's in-use dict still reads the new values.
        self.assertFalse(os.path.exists(east.snapshot_filename))
        self.assertFalse(os.path.exists(batch1_state))
        finish_next.set()
        self.assertEqual(self.expect('next_recheck'), ('330100', '330200'))
        next_child.join(TIMEOUT)
        self.assertEqual(next_child.exitcode, 0)
        self.assertFalse(os.path.exists(nxt.snapshot_filename))


if __name__ == '__main__':
    unittest.main()
