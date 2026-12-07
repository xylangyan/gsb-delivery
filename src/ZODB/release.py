"""Cross-database release signing.

This module decides whether a *release* (an actual outbound clearance)
may be signed for a *sku* (a stock keeping unit).

Sources
    Ordinary ZODB databases ("source libraries").  Each source stores,
    for a stable ``sku``, a persistent inventory licence
    (:class:`SkuLicense`) and a stable, pre-existing hold slot
    (:class:`ReleaseLocation`).  Adding or removing a hold revises the
    slot (and the licence that mirrors it).

Signer
    A separate database ("the signing library") in which the actual
    release records are written.  Nothing is ever written to a source;
    sources participate only as read witnesses.

A route is a set of ``(database, oid, revision)`` witnesses read by one
preview.  It is valid only while every one of those revisions is still
current.  Signing takes the source commit locks, re-checks every witness
under those locks in the same two-phase commit that writes the release
record, and only then lets the record finish.  A concurrent source edit
therefore either commits before the check (and invalidates the route) or
waits for the signing transaction and commits after it.  Since the record
can finish only after the checks pass, a release is written at most once
for the chosen route, and none is written when every route is invalid.
"""

import logging

import persistent
import persistent.mapping
import persistent.list
import transaction

from ZODB.Connection import TransactionMetaData
from ZODB.POSException import POSError
from ZODB.POSException import POSKeyError
from ZODB.POSException import ReadConflictError

log = logging.getLogger(__name__)


class ReleaseError(POSError):
    """Base class for release decision errors."""


class NoRouteError(ReleaseError):
    """Raised when no previewed route is still valid."""

    def __init__(self, sku, routes, invalid):
        self.sku = sku
        self.routes = tuple(routes)
        self.invalid = tuple(invalid)
        details = ', '.join(
            '%s:%r@%r' % (w.database_name, w.oid, w.serial)
            for w in self.invalid)
        ReleaseError.__init__(
            self,
            "No valid release route for sku %r; invalid witnesses: %s"
            % (sku, details or 'none'))


class WitnessConflict(ReadConflictError):
    """A previewed source revision is no longer current."""

    def __init__(self, witness, current=None):
        self.witness = witness
        self.current = current
        ReadConflictError.__init__(self, oid=witness.oid)


class ReleaseLocation(persistent.Persistent):
    """The stable home of an sku's hold slot in one source.

    It exists before any hold is placed.  Adding or removing a hold
    revises ``hold`` on this object; it is never replaced, so its oid is
    a stable address for the slot.
    """

    def __init__(self, sku=None, hold=None):
        self.sku = sku
        self.hold = hold


class SkuLicense(persistent.Persistent):
    """The inventory licence for an sku in one source.

    ``location`` names the source database and oid of the sku's
    ``ReleaseLocation``.  ``licensed`` records whether the inventory
    licence is currently in force; ``hold`` mirrors the slot so that a
    hold revision also revises the licence, and any route that read
    either object is invalidated.
    """

    def __init__(self, sku=None, location=None, licensed=True, hold=None):
        self.sku = sku
        self.location = location
        self.licensed = licensed
        self.hold = hold


class Witness:
    """A single ``(database, oid, revision)`` a route depends on."""

    __slots__ = ('database_name', 'oid', 'serial')

    def __init__(self, database_name, oid, serial):
        if not isinstance(database_name, str):
            raise TypeError("database_name must be text")
        if not isinstance(oid, bytes):
            raise TypeError("oid must be bytes")
        if not isinstance(serial, bytes):
            raise TypeError("serial must be bytes")
        self.database_name = database_name
        self.oid = oid
        self.serial = serial

    def __eq__(self, other):
        if not isinstance(other, Witness):
            return NotImplemented
        return ((self.database_name, self.oid, self.serial)
                == (other.database_name, other.oid, other.serial))

    def __hash__(self):
        return hash((self.database_name, self.oid, self.serial))

    def __repr__(self):
        return 'Witness(%r, %r, %r)' % (
            self.database_name, self.oid, self.serial)


class Route:
    """A previewed release route.

    A route is backed by several source revisions that were all read by
    one preview.  It is good only while all of those revisions remain
    current.
    """

    __slots__ = ('sku', 'source_name', 'witnesses', 'preview_id')

    def __init__(self, sku, source_name, witnesses, preview_id=None):
        self.sku = sku
        self.source_name = source_name
        self.witnesses = tuple(witnesses)
        self.preview_id = preview_id

    def __repr__(self):
        return 'Route(%r, %r, %r)' % (
            self.sku, self.source_name, self.witnesses)

    def __eq__(self, other):
        if not isinstance(other, Route):
            return NotImplemented
        return ((self.sku, self.source_name, self.witnesses)
                == (other.sku, other.source_name, other.witnesses))

    def __hash__(self):
        return hash((self.sku, self.source_name, self.witnesses))


class ReleaseLedger(persistent.Persistent):
    """The signing library's record of signed releases."""

    def __init__(self):
        self.releases = persistent.list.PersistentList()
        self.route_log = persistent.list.PersistentList()

    def add(self, record, log):
        self.releases.append(record)
        self.route_log.append(log)


class ReleaseRecord(persistent.Persistent):
    """A signed release in the signing library.

    It stores the object identity and revision that were actually chosen
    when the route was previewed.  Signing does not re-read the source
    fields to derive them: a stale revision would otherwise be
    indistinguishable from a fresh one.  ``signed_at`` is reserved for
    application metadata; the storage assigned tid is available as
    ``_p_serial`` after signing.
    """

    def __init__(self, sku=None, witnesses=(), route_index=None,
                 signed_at=None):
        self.sku = sku
        self.witnesses = tuple(
            (w.database_name, w.oid, w.serial) for w in witnesses)
        self.route_index = route_index
        self.signed_at = signed_at


class RouteLog(persistent.Persistent):
    """The previewed routes an actual signature was chosen from."""

    def __init__(self, preview, route):
        self.sku = preview.sku
        self.preview_id = preview.preview_id
        self.candidates = [
            (r.source_name, tuple(
                (w.database_name, w.oid, w.serial) for w in r.witnesses))
            for r in preview.routes]
        self.chosen = (route.source_name, tuple(
            (w.database_name, w.oid, w.serial) for w in route.witnesses))


class Preview:
    """The result of a preview: a frozen snapshot of candidate routes."""

    def __init__(self, signer, sku, routes, source_tids, preview_id):
        self._signer = signer
        self.sku = sku
        self.routes = tuple(routes)
        self.source_tids = dict(source_tids)
        self.preview_id = preview_id

    def __repr__(self):
        return 'Preview(%r, %d routes)' % (self.sku, len(self.routes))

    def sign(self, route_index=0, transaction_manager=None, barrier=None,
             max_attempts=3):
        """Sign the first valid route at or after ``route_index``.

        Every attempt uses the routes frozen by this preview; a retry
        never re-previews.  ``barrier``, if given, is called as
        ``barrier.wait(route)`` after the record is prepared but before
        the commit checks run.  Returns the written release record.
        """
        return self._signer.sign(
            self, route_index=route_index,
            transaction_manager=transaction_manager, barrier=barrier,
            max_attempts=max_attempts)


class ReleaseSigner:
    """Preview routes against sources and sign actual releases.

    :param databases: mapping of database name to ``ZODB.DB`` for the
        sources and the signer.
    :param signer: the database name of the signing library.
    """

    def __init__(self, databases, signer, max_routes=5):
        self.databases = dict(databases)
        if signer not in self.databases:
            raise KeyError(signer)
        self.signer_name = signer
        self.max_routes = max_routes
        self._next_preview_id = 0

    # -- preview -------------------------------------------------------

    def preview(self, sku, sources=None):
        """List a bounded number of alternative routes for ``sku``.

        ``sources``, if given, is the approval order of source names to
        consider; by default every source is considered in sorted
        order.  At most ``max_routes`` routes are returned.  A route is
        offered only when its source currently has a licence in force
        and no hold.
        """
        names = self._source_names(sources)
        routes = []
        source_tids = {}
        for name in names:
            if len(routes) >= self.max_routes:
                break
            db = self.databases[name]
            source_tids[name] = db._mvcc_storage.lastTransaction()
            route = self._preview_source(name, db, sku)
            if route is not None:
                routes.append(route)

        preview_id = self._next_preview_id
        self._next_preview_id += 1
        routes = [Route(route.sku, route.source_name, route.witnesses,
                        preview_id) for route in routes]
        return Preview(self, sku, routes, source_tids, preview_id)

    def _source_names(self, sources):
        if sources is None:
            names = sorted(
                name for name in self.databases
                if name != self.signer_name)
        else:
            names = list(sources)
            for name in names:
                if name == self.signer_name:
                    raise ReleaseError(
                        "The signing database cannot be a source")
                if name not in self.databases:
                    raise KeyError(name)
        return names

    def _preview_source(self, name, db, sku):
        tm = transaction.TransactionManager()
        conn = db.open(transaction_manager=tm)
        try:
            license = self._find_license(conn, sku)
            if license is None:
                return None
            location = self._get_location(conn, license, sku)
            if not license.licensed or license.hold is not None:
                return None
            if location.hold is not None:
                return None
            witnesses = (
                Witness(name, license._p_oid, license._p_serial),
                Witness(name, location._p_oid, location._p_serial),
            )
            return Route(sku, name, witnesses)
        finally:
            conn.close()

    def _find_license(self, conn, sku):
        licenses = conn.root().get('sku_licenses', {})
        try:
            return licenses[sku]
        except KeyError:
            return None

    def _get_location(self, conn, license, sku):
        location_ref = license.location
        if location_ref is None:
            raise ReleaseError("No hold slot for sku %r" % (sku,))
        _, oid = location_ref
        location = conn.get(oid)
        if location is None:
            raise ReleaseError("No hold slot for sku %r" % (sku,))
        return location

    # -- signing -------------------------------------------------------

    def sign(self, preview, route_index=0, transaction_manager=None,
             barrier=None, max_attempts=3):
        """Sign the first valid route in ``preview`` at/after the index."""
        if transaction_manager is None:
            transaction_manager = transaction.TransactionManager()

        remaining = list(enumerate(preview.routes))[route_index:]
        invalid = []

        while remaining:
            index, route = remaining[0]
            stale = self._stale_witnesses(route)
            if stale:
                invalid.extend(stale)
                remaining.pop(0)
                continue

            attempts = 0
            while True:
                try:
                    record = self._attempt(
                        preview, route, index, transaction_manager, barrier)
                except WitnessConflict as exc:
                    invalid.append(exc.witness)
                    remaining.pop(0)
                    break
                except transaction.interfaces.TransientError:
                    # A read conflict, undo conflict, or rollback: retry
                    # with the same frozen witness set.
                    attempts += 1
                    if attempts >= max_attempts:
                        raise
                    continue
                return record

        raise NoRouteError(
            preview.sku, [route for _, route in remaining], invalid)

    def _stale_witnesses(self, route):
        stale = []
        for witness in route.witnesses:
            db = self.databases[witness.database_name]
            current = _current_serial(db, witness.oid)
            if current != witness.serial:
                stale.append(witness)
        return stale

    def _attempt(self, preview, route, route_index, tm, barrier):
        db = self.databases[self.signer_name]
        conn = db.open(transaction_manager=tm)
        participants = []
        committed = False
        try:
            record = self._write(conn, route, preview, route_index)

            if barrier is not None:
                barrier.wait(route)

            participants = self._participants(route, conn)
            transaction_ = tm.get()
            for participant in participants:
                transaction_.join(participant)

            tm.commit()
            committed = True
            return record
        finally:
            for participant in participants:
                participant.release()
            if not committed:
                self._abort(tm)
            conn.close()

    def _write(self, conn, route, preview, route_index):
        root = conn.root()
        ledger = root.get('release_ledger')
        if ledger is None:
            ledger = root['release_ledger'] = ReleaseLedger()
            conn.add(ledger)
        record = ReleaseRecord(sku=route.sku, witnesses=route.witnesses,
                               route_index=route_index)
        ledger.add(record, RouteLog(preview, route))
        return record

    def _participants(self, route, conn):
        by_source = {}
        for witness in route.witnesses:
            by_source.setdefault(witness.database_name, []).append(witness)
        # Sort *after* the signer so the source commit locks remain held
        # until the release record has finished committing.  Verification
        # itself runs in the commit phase, before any finish.
        key_prefix = conn.sortKey() + ':'
        return [
            VerificationParticipant(
                self.databases[name], by_source[name], key_prefix + name)
            for name in sorted(by_source)]

    def _abort(self, tm):
        try:
            tm.get().abort()
        except Exception:
            log.exception("Error aborting release transaction")


class VerificationParticipant:
    """A read-witness participant in the signing transaction.

    It sorts *after* the signer, so its ``tpc_begin`` (which acquires the
    source commit lock) runs after the release record has been prepared
    but before any ``tpc_finish``, and its ``commit`` verifies every
    witness under that lock.  It never stores anything: on finish or
    abort it releases the lock without writing a transaction.
    """

    def __init__(self, db, witnesses, sort_key):
        self._db = db
        self._witnesses = tuple(witnesses)
        self._sort_key = sort_key
        self._instance = None
        self._meta = None

    def sortKey(self):
        return self._sort_key

    def tpc_begin(self, transaction):
        if self._instance is not None:
            return
        instance = self._db._mvcc_storage.new_instance()
        meta = _transaction_meta(transaction)
        instance.tpc_begin(meta)
        self._instance = instance
        self._meta = meta

    def commit(self, transaction):
        if self._instance is None:
            return
        for witness in self._witnesses:
            try:
                self._instance.checkCurrentSerialInTransaction(
                    witness.oid, witness.serial, self._meta)
            except ReadConflictError:
                raise WitnessConflict(witness) from None

    def tpc_vote(self, transaction):
        pass

    def tpc_finish(self, transaction):
        self.release()

    def abort(self, transaction):
        self.release()

    def tpc_abort(self, transaction):
        self.release()

    def release(self):
        instance, meta = self._instance, self._meta
        self._instance = self._meta = None
        if instance is None:
            return
        try:
            instance.tpc_abort(meta)
        finally:
            instance.release()


def _transaction_meta(transaction):
    return TransactionMetaData(
        getattr(transaction, 'user', ''),
        getattr(transaction, 'description', ''),
        getattr(transaction, 'extension', None))


def _current_serial(db, oid):
    """Return the current serial of ``oid`` in ``db``."""
    storage = db._mvcc_storage._storage
    try:
        return storage.getTid(oid)
    except POSKeyError:
        return None


def make_source(db, sku, licensed=True, hold=None):
    """Create the licence and pre-existing hold slot for ``sku``.

    This is ordinary setup, using ordinary source concurrency; it is not
    part of signing.
    """
    tm = transaction.TransactionManager()
    conn = db.open(transaction_manager=tm)
    root = conn.root()
    licenses = root.get('sku_licenses')
    if licenses is None:
        licenses = root['sku_licenses'] = \
            persistent.mapping.PersistentMapping()
    location = ReleaseLocation(sku, hold)
    conn.add(location)
    license = SkuLicense(sku, (db.database_name, location._p_oid),
                         licensed, hold)
    conn.add(license)
    licenses[sku] = license
    tm.commit()
    conn.close()
    return license, location


def set_hold(db, sku, hold):
    """Add (``hold`` is not None) or remove (``hold`` is None) a hold.

    Both operations revise the same pre-existing slot, so a previewed
    route that read it is invalidated.
    """
    tm = transaction.TransactionManager()
    conn = db.open(transaction_manager=tm)
    root = conn.root()
    license = root['sku_licenses'][sku]
    source_name, oid = license.location
    if source_name != db.database_name:
        raise ReleaseError(
            "Hold slot for sku %r belongs to source %r, not %r"
            % (sku, source_name, db.database_name))
    location = conn.get(oid)
    license.hold = hold
    location.hold = hold
    tm.commit()
    conn.close()
    return location


def set_licensed(db, sku, licensed):
    """Withdraw (``False``) or restore (``True``) an inventory licence."""
    tm = transaction.TransactionManager()
    conn = db.open(transaction_manager=tm)
    root = conn.root()
    license = root['sku_licenses'][sku]
    license.licensed = licensed
    tm.commit()
    conn.close()
    return license
