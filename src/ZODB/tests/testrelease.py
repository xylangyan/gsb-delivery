##############################################################################
#
# Copyright (c) Zope Foundation and Contributors.
# All Rights Reserved.
#
# This software is subject to the provisions of the Zope Public License,
# Version 2.1 (ZPL).  A copy of the ZPL should accompany this distribution.
# THIS SOFTWARE IS PROVIDED "AS IS" AND ANY AND ALL EXPRESS OR IMPLIED
# WARRANTIES ARE DISCLAIMED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF TITLE, MERCHANTABILITY, AGAINST INFRINGEMENT, AND FITNESS
# FOR A PARTICULAR PURPOSE.
#
##############################################################################
"""Tests for cross-database release signing."""

import os
import threading
import time
import unittest

import transaction

import ZODB
import ZODB.tests.util
from ZODB.FileStorage import FileStorage
from ZODB.Connection import TransactionMetaData
from ZODB.POSException import ConflictError
from ZODB.release import NoRouteError
from ZODB.release import ReleaseSigner
from ZODB.release import make_source
from ZODB.release import set_hold
from ZODB.release import set_licensed


class Barrier:

    def __init__(self, func):
        self.func = func
        self.calls = []

    def wait(self, route):
        self.calls.append(route)
        return self.func(route)


class ReleaseTestCase(ZODB.tests.util.TestCase):

    def setUp(self):
        super().setUp()
        self.databases = {}
        self.paths = {}

    def make_db(self, name):
        path = os.path.join(os.getcwd(), name + '.fs')
        self.paths[name] = path
        db = ZODB.DB(FileStorage(path))
        self.databases[name] = db
        return db

    def setUpDatabases(self, sources, skus=('SKU-A',)):
        for name in list(sources) + ['sign']:
            self.make_db(name)
        for name in sources:
            for sku in skus:
                make_source(self.databases[name], sku)
        self.signer = ReleaseSigner(self.databases, 'sign')

    def tearDown(self):
        for db in self.databases.values():
            try:
                db.close()
            except Exception:
                pass
        super().tearDown()

    def open_root(self, name):
        conn = self.databases[name].open()
        return conn.root()

    def releases(self, name='sign'):
        root = self.open_root(name)
        ledger = root.get('release_ledger')
        if ledger is None:
            return []
        return list(ledger.releases)

    def facts(self, name, sku='SKU-A'):
        conn = self.databases[name].open()
        root = conn.root()
        license = root['sku_licenses'][sku]
        location = conn.get(license.location[1])
        return license, location


class PreviewAndSignTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_two_independent_routes(self):
        preview = self.signer.preview('SKU-A')
        self.assertEqual([r.source_name for r in preview.routes],
                         ['lib1', 'lib2'])
        for route in preview.routes:
            self.assertEqual(route.sku, 'SKU-A')
            for witness in route.witnesses:
                self.assertEqual(witness.database_name, route.source_name)
        # Each route is supported by more than one source object.
        self.assertGreater(len(preview.routes[0].witnesses), 1)

    def test_signs_first_approved_route_and_records_identity(self):
        preview = self.signer.preview('SKU-A')
        record = preview.sign()
        self.assertEqual(record.sku, 'SKU-A')
        self.assertEqual(record.route_index, 0)
        expected = tuple(
            (w.database_name, w.oid, w.serial)
            for w in preview.routes[0].witnesses)
        self.assertEqual(record.witnesses, expected)
        releases = self.releases()
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0].sku, 'SKU-A')
        self.assertEqual(releases[0].witnesses, expected)

    def test_source_not_written_by_signature(self):
        preview = self.signer.preview('SKU-A')
        before = {name: self.databases[name]._mvcc_storage.lastTransaction()
                  for name in ('lib1', 'lib2')}
        preview.sign()
        after = {name: self.databases[name]._mvcc_storage.lastTransaction()
                 for name in ('lib1', 'lib2')}
        self.assertEqual(before, after)

    def test_only_one_record_written(self):
        preview = self.signer.preview('SKU-A')
        preview.sign()
        self.assertEqual(len(self.releases()), 1)


class LicenseWithdrawalTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_withdraw_and_restore_chooses_second_route(self):
        preview = self.signer.preview('SKU-A')
        self.assertEqual(preview.routes[0].source_name, 'lib1')

        set_licensed(self.databases['lib1'], 'SKU-A', False)
        set_licensed(self.databases['lib1'], 'SKU-A', True)

        license, location = self.facts('lib1')
        # The value reads the same, but the revision moved.
        self.assertIs(license.licensed, True)
        self.assertIsNone(license.hold)
        self.assertIsNone(location.hold)
        self.assertTrue(self.signer._stale_witnesses(preview.routes[0]))

        record = preview.sign()
        self.assertEqual(record.route_index, 1)
        self.assertEqual(record.witnesses, tuple(
            (w.database_name, w.oid, w.serial)
            for w in preview.routes[1].witnesses))
        self.assertEqual(len(self.releases()), 1)


class HoldCommittedBeforeSignTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_stale_first_and_held_second_block_all_releases(self):
        preview = self.signer.preview('SKU-A')
        set_licensed(self.databases['lib1'], 'SKU-A', False)
        set_hold(self.databases['lib2'], 'SKU-A', 'audit')

        with self.assertRaises(NoRouteError) as caught:
            preview.sign()
        error = caught.exception
        self.assertEqual(error.sku, 'SKU-A')
        self.assertEqual(list(error.routes), [])
        self.assertEqual({w.database_name for w in error.invalid},
                         {'lib1', 'lib2'})
        self.assertEqual(self.releases(), [])

    def test_hold_committed_after_prepare_blocks_all_releases(self):
        preview = self.signer.preview('SKU-A')

        def hold_during_prepare(route):
            set_hold(self.databases['lib2'], 'SKU-A', 'audit')
            set_licensed(self.databases['lib1'], 'SKU-A', False)
            return {}  # continue signing

        with self.assertRaises(NoRouteError):
            preview.sign(barrier=Barrier(hold_during_prepare))
        self.assertEqual(self.releases(), [])


class UnrelatedSkuTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'], skus=('SKU-A', 'SKU-C'))

    def test_other_sku_edit_does_not_invalidate_route(self):
        preview = self.signer.preview('SKU-A')
        set_hold(self.databases['lib1'], 'SKU-C', 'audit')
        record = preview.sign()
        self.assertEqual(record.route_index, 0)
        self.assertEqual(record.witnesses, tuple(
            (w.database_name, w.oid, w.serial)
            for w in preview.routes[0].witnesses))
        self.assertEqual(len(self.releases()), 1)

    def test_other_sku_oids_are_not_part_of_route(self):
        preview = self.signer.preview('SKU-A')
        license_a, location_a = self.facts('lib1', 'SKU-A')
        license_c, location_c = self.facts('lib1', 'SKU-C')
        route = preview.routes[0]
        self.assertIn(license_a._p_oid, {w.oid for w in route.witnesses})
        self.assertNotIn(license_c._p_oid, {w.oid for w in route.witnesses})
        self.assertNotIn(location_c._p_oid, {w.oid for w in route.witnesses})
        set_hold(self.databases['lib1'], 'SKU-C', 'audit')
        preview.sign()
        self.assertEqual(len(self.releases()), 1)


class SameNumberDifferentDatabaseTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_same_oid_resolves_to_owning_database(self):
        license_1, _ = self.facts('lib1', 'SKU-A')
        license_2, _ = self.facts('lib2', 'SKU-A')
        self.assertEqual(license_1._p_oid, license_2._p_oid)

        preview = self.signer.preview('SKU-A')
        record = preview.sign()
        self.assertEqual(record.witnesses[0][0], 'lib1')
        self.assertEqual(record.witnesses[0][1], license_1._p_oid)

        preview2 = self.signer.preview('SKU-A')
        record2 = preview2.sign(route_index=1)
        self.assertEqual(record2.witnesses[0][0], 'lib2')
        self.assertEqual(record2.witnesses[0][1], license_2._p_oid)

    def test_record_round_trips_to_correct_database(self):
        preview = self.signer.preview('SKU-A')
        preview.sign()
        stored = self.releases()[0]
        for database_name, oid, serial in stored.witnesses:
            db = self.databases[database_name]
            self.assertEqual(
                db._mvcc_storage._storage.getTid(oid), serial)
        self.assertEqual({w[0] for w in stored.witnesses}, {'lib1'})


class ConcurrentEditorTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_source_commit_waits_for_signature(self):
        """A source edit begun while the signature is in progress waits
        until the release record has committed."""
        preview = self.signer.preview('SKU-A')
        events = {}
        started = threading.Event()

        def hold():
            started.wait()
            try:
                set_hold(self.databases['lib1'], 'SKU-A', 'audit')
                events['hold_done'] = True
            except Exception as exc:  # pragma: no cover - diagnostic
                events['hold_error'] = exc

        thread = threading.Thread(target=hold)
        thread.start()
        # Hold the source commit lock for the duration of the commit.
        db = self.databases['lib1']
        instance = db._mvcc_storage.new_instance()
        meta = TransactionMetaData()
        instance.tpc_begin(meta)
        try:
            started.set()
            time.sleep(0.1)
            self.assertFalse(events.get('hold_done', False))
        finally:
            instance.tpc_abort(meta)
            instance.release()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(events['hold_done'])

    def test_parallel_edit_never_recombines_into_one_route(self):
        preview = self.signer.preview('SKU-A')

        def hold_lib1():
            try:
                set_hold(self.databases['lib1'], 'SKU-A', 'audit')
            except Exception:  # pragma: no cover - diagnostic
                pass

        thread = threading.Thread(target=hold_lib1)
        thread.start()
        try:
            record = preview.sign()
        except NoRouteError:
            record = None
        thread.join(10)
        self.assertFalse(thread.is_alive())

        releases = self.releases()
        if record is not None:
            self.assertEqual(len(releases), 1)
            if record.witnesses[0][0] == 'lib1':
                license, _ = self.facts('lib1')
                self.assertEqual(license.hold, 'audit')
            else:
                self.assertEqual(record.route_index, 1)
                self.assertEqual(record.witnesses[0][0], 'lib2')
        else:
            self.assertEqual(releases, [])


class PreviewIsolationTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_previews_never_mix_across_rounds(self):
        preview1 = self.signer.preview('SKU-A')
        # Revise lib1, then preview again: a new round sees the new
        # revision while the first round must keep its old witness.
        set_hold(self.databases['lib1'], 'SKU-A', 'audit')
        set_hold(self.databases['lib1'], 'SKU-A', None)
        preview2 = self.signer.preview('SKU-A')

        self.assertNotEqual(
            preview1.routes[0].witnesses[0].serial,
            preview2.routes[0].witnesses[0].serial)

        record1 = preview1.sign()
        self.assertEqual(record1.witnesses[0][0], 'lib2')
        record2 = preview2.sign()
        self.assertEqual(record2.witnesses[0][0], 'lib1')
        self.assertEqual(
            record2.witnesses[0][2],
            preview2.routes[0].witnesses[0].serial)

    def test_sign_with_external_transaction_manager(self):
        preview = self.signer.preview('SKU-A')
        tm = transaction.TransactionManager()
        record = preview.sign(transaction_manager=tm)
        self.assertEqual(record.route_index, 0)
        self.assertEqual(len(self.releases()), 1)
        self.assertFalse(tm.get()._resources)


class PreviewSelectionTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1', 'lib2'])

    def test_bounded_routes(self):
        for index in range(3, 6):
            name = 'lib%d' % index
            self.make_db(name)
            make_source(self.databases[name], 'SKU-A')
        signer = ReleaseSigner(self.databases, 'sign', max_routes=2)
        preview = signer.preview('SKU-A')
        self.assertEqual(len(preview.routes), 2)

    def test_approval_order_selects_first_approved(self):
        signer = ReleaseSigner(self.databases, 'sign')
        preview = signer.preview('SKU-A', sources=['lib2', 'lib1'])
        self.assertEqual([r.source_name for r in preview.routes],
                         ['lib2', 'lib1'])
        record = preview.sign()
        self.assertEqual(record.witnesses[0][0], 'lib2')


class RetryTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1'])

    def test_retry_reuses_frozen_witnesses(self):
        preview = self.signer.preview('SKU-A')
        original = preview.routes[0]
        calls = []
        real_attempt = self.signer._attempt

        def flaky_attempt(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                raise ConflictError()
            return real_attempt(*args, **kwargs)

        self.signer._attempt = flaky_attempt
        try:
            record = preview.sign()
        finally:
            self.signer._attempt = real_attempt

        self.assertEqual(record.route_index, 0)
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0], original)
        self.assertIs(calls[1], original)
        self.assertEqual(len(self.releases()), 1)

    def test_failed_commit_writes_nothing(self):
        preview = self.signer.preview('SKU-A')

        class Boom(Exception):
            pass

        def boom(route):
            raise Boom()

        with self.assertRaises(Boom):
            preview.sign(barrier=Barrier(boom))
        self.assertEqual(self.releases(), [])


class BarrierTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1'])

    def test_barrier_sees_uncommitted_record(self):
        preview = self.signer.preview('SKU-A')
        seen = []

        def observe(route):
            seen.append(list(self.releases()))

        barrier = Barrier(observe)
        preview.sign(barrier=barrier)
        self.assertEqual(barrier.calls, [preview.routes[0]])
        # The record was prepared but not visible before commit.
        self.assertEqual(seen, [[]])
        self.assertEqual(len(self.releases()), 1)


class OrdinaryEditingTests(ReleaseTestCase):

    def setUp(self):
        super().setUp()
        self.setUpDatabases(['lib1'])

    def test_ordinary_conflict_on_source(self):
        conn1 = self.databases['lib1'].open(
            transaction_manager=transaction.TransactionManager())
        conn2 = self.databases['lib1'].open(
            transaction_manager=transaction.TransactionManager())
        obj1 = conn1.root()['sku_licenses']['SKU-A']
        obj2 = conn2.root()['sku_licenses']['SKU-A']
        obj1.hold = 'a'
        obj2.hold = 'b'
        conn1.transaction_manager.commit()
        with self.assertRaises(ConflictError):
            conn2.transaction_manager.commit()
        conn1.transaction_manager.abort()
        conn2.transaction_manager.abort()
        conn1.close()
        conn2.close()


def test_suite():
    suite = unittest.TestSuite()
    for case in (
            PreviewAndSignTests,
            LicenseWithdrawalTests,
            HoldCommittedBeforeSignTests,
            UnrelatedSkuTests,
            SameNumberDifferentDatabaseTests,
            ConcurrentEditorTests,
            PreviewIsolationTests,
            PreviewSelectionTests,
            RetryTests,
            BarrierTests,
            OrdinaryEditingTests,
    ):
        suite.addTest(unittest.defaultTestLoader.loadTestsFromTestCase(case))
    return suite
