"""Support for retroactive corrections ("backfills") of attributions.

This module adds a correction layer on top of
pygrametl.tables.SlowlyChangingDimension for setups where documents are
attributed by means of slowly changing dimensions and aggregated into
reports that may already have been published when a correction arrives.

A typical use is a chain of stores where numbered terminals are handed
over between stores. Each incoming document is attributed to the store
that operated the terminal on the shipment date and further to the
region the store belonged to on that date. Daily reports are published
per region. Later, corrections can arrive:

- a terminal handover is backfilled or its effective date is corrected
- a store's region is backfilled with a new effective date
- the source system sends a higher revision of a document (e.g., using
  another terminal)

AttributionBackfill applies such corrections to the slowly changing
dimensions and recomputes only the stored documents whose attribution
can be affected: when a terminal handover is corrected, only documents
for the involved terminals and the business dates where the assignment
actually changed are read; when a store's region is corrected, only
documents currently attributed to that store inside the affected
effective range are read. Only documents whose attribution really
changes are written back, and only the daily report amounts that
actually change are updated. Every real change is logged with the old
and new attribution so it can be looked up by document number even
when the report amounts cancel out.

Published daily reports are immutable snapshots: they keep the document
revision, store, and region that were used when the report was
published. After the books are closed, the original tickets stay in the
sealed archive and correction jobs cannot open them; all recomputation
is done from the document fields kept in the warehouse at load time.

Jobs that do not use this correction layer are unaffected and keep
using scdensure and lookuprowasof on the dimensions as usual.
"""

__all__ = [
    "ArchiveClosedError",
    "ReportClosedError",
    "BackfillResult",
    "TicketArchive",
    "AttributionBackfill",
]

import pygrametl


class ArchiveClosedError(Exception):
    """Raised when a sealed ticket archive is opened."""


class ReportClosedError(Exception):
    """Raised when a published (closed) daily report is republished."""


class BackfillResult(object):
    """The outcome of one retroactive correction.

    Attributes:

    - batchid: the id of the correction batch. All changes logged by
      the correction carry this id.
    - scanned: the number of stored documents that were read as
      candidates for recomputation.
    - changed: a list of dicts, one for each document whose attribution
      actually changed. Each dict holds the keys docno, revision,
      shipdate, amount, oldstore, newstore, oldregion, and newregion.
    - reportdeltas: a dict mapping (shipdate, region) to the net amount
      change applied to the current daily report. Only non-zero deltas
      appear, so it can be empty even when changed is not (e.g., when
      documents move between stores in the same region).
    """

    def __init__(self, batchid):
        self.batchid = batchid
        self.scanned = 0
        self.changed = []
        self.reportdeltas = {}

    def __repr__(self):
        return "BackfillResult(batchid=%r, scanned=%r, changed=%r, reportdeltas=%r)" % (
            self.batchid,
            self.scanned,
            self.changed,
            self.reportdeltas,
        )


class TicketArchive(object):
    """The archive holding the original tickets after the books close.

    Original tickets are deposited when the documents are loaded. When
    the books are closed (a daily report is published), the archive is
    sealed and the tickets can no longer be opened. Correction jobs
    recompute from the document fields kept in the warehouse and never
    need the originals.
    """

    def __init__(self):
        self._tickets = []
        self._sealed = False

    @property
    def sealed(self):
        """True if the books have been closed and the archive sealed."""
        return self._sealed

    def deposit(self, ticket):
        """Deposit an original ticket. Only possible before sealing."""
        if self._sealed:
            raise ArchiveClosedError(
                "The books are closed; tickets cannot be deposited"
            )
        self._tickets.append(dict(ticket))

    def seal(self):
        """Seal the archive. Afterwards it cannot be opened anymore."""
        self._sealed = True

    def open(self):
        """Return the deposited tickets. Fails once the archive is sealed."""
        if self._sealed:
            raise ArchiveClosedError(
                "The books are closed; the original tickets cannot be opened"
            )
        return list(self._tickets)


class AttributionBackfill(object):
    """Applies retroactive corrections to attributions and daily reports.

    The attributions are resolved by means of two SlowlyChangingDimension
    objects: one mapping a terminal to the store operating it and one
    mapping a store to its region, both versioned with fromatt/toatt.
    Documents are stored with the fields needed for later reconciliation
    (document number, revision, terminal, shipment date, amount) together
    with the resolved attribution and the dimension version keys used.
    """

    def __init__(
        self,
        terminaldim,
        storedim,
        connection=None,
        documenttable="document",
        reporttable="report_current",
        snapshottable="report_snapshot",
        snapshotlinetable="report_snapshot_line",
        changelogtable="attribution_change",
        terminalvalueatt=None,
        storevalueatt=None,
        archive=None,
    ):
        """Arguments:

        - terminaldim: a SlowlyChangingDimension mapping a terminal to
          the store operating it. It must use fromatt and toatt and have
          a single lookup attribute (the terminal number).
        - storedim: a SlowlyChangingDimension mapping a store to its
          region. It must use fromatt and toatt and have a single lookup
          attribute (the store).
        - connection: the ConnectionWrapper holding the tables owned by
          this object. If not given, the default target connection is
          used.
        - documenttable: name of the table holding the stored documents.
          Default: document
        - reporttable: name of the table holding the current daily
          report amounts. Default: report_current
        - snapshottable: name of the table holding the published daily
          report totals. Default: report_snapshot
        - snapshotlinetable: name of the table holding the document
          lines behind a published daily report. Default:
          report_snapshot_line
        - changelogtable: name of the table logging attribution changes.
          Default: attribution_change
        - terminalvalueatt: the attribute of terminaldim holding the
          store. If not given, the single attribute that is neither a
          lookup nor a versioning attribute is used.
        - storevalueatt: the attribute of storedim holding the region.
          If not given, it is found like terminalvalueatt.
        - archive: an optional TicketArchive that is sealed when the
          first daily report is published.
        """
        self.terminaldim = terminaldim
        self.storedim = storedim
        if connection is None:
            connection = pygrametl.getdefaulttargetconnection()
        self.connection = connection
        self.documenttable = documenttable
        self.reporttable = reporttable
        self.snapshottable = snapshottable
        self.snapshotlinetable = snapshotlinetable
        self.changelogtable = changelogtable
        self.terminalvalueatt = terminalvalueatt or self._findvalueatt(terminaldim)
        self.storevalueatt = storevalueatt or self._findvalueatt(storedim)
        self.archive = archive

    @staticmethod
    def _findvalueatt(dim):
        versioning = {dim.fromatt, dim.toatt, dim.versionatt, dim.orderingatt}
        candidates = [
            att
            for att in dim.attributes
            if att not in dim.lookupatts and att not in versioning
        ]
        if len(candidates) != 1:
            raise ValueError(
                "Cannot decide which attribute of %s holds the assigned "
                "value; pass it explicitly" % (dim.name,)
            )
        return candidates[0]

    def createtables(self):
        """Create the tables owned by this object.

        The dimension tables are not created; they belong to the given
        dimensions.
        """
        statements = [
            "CREATE TABLE %s ("
            "docno TEXT PRIMARY KEY, revision INTEGER, terminal TEXT, "
            "shipdate TEXT, amount NUMERIC, store TEXT, region TEXT, "
            "terminalversion INTEGER, storeversion INTEGER)" % self.documenttable,
            "CREATE TABLE %s ("
            "shipdate TEXT, region TEXT, amount NUMERIC, "
            "PRIMARY KEY (shipdate, region))" % self.reporttable,
            "CREATE TABLE %s ("
            "snapshotid INTEGER, shipdate TEXT, region TEXT, "
            "amount NUMERIC, PRIMARY KEY (snapshotid, region))" % self.snapshottable,
            "CREATE TABLE %s ("
            "snapshotid INTEGER, docno TEXT, revision INTEGER, "
            "terminal TEXT, store TEXT, region TEXT, amount NUMERIC, "
            "PRIMARY KEY (snapshotid, docno))" % self.snapshotlinetable,
            "CREATE TABLE %s ("
            "changeid INTEGER PRIMARY KEY, batchid INTEGER, docno TEXT, "
            "revision INTEGER, shipdate TEXT, amount NUMERIC, "
            "oldstore TEXT, newstore TEXT, oldregion TEXT, newregion TEXT)"
            % self.changelogtable,
        ]
        for sql in statements:
            self.connection.execute(sql)

    # Loading and publishing

    def loaddocument(self, row):
        """Store a document and add it to the current daily report.

        The row must hold docno, revision, terminal, shipdate, and
        amount. The attribution is resolved as of the shipment date and
        stored together with the dimension version keys used, such that
        later corrections can recompute without the original ticket.
        """
        store, region, terminalversion, storeversion = self._resolve(
            row["terminal"], row["shipdate"]
        )
        args = {
            "docno": row["docno"],
            "revision": row["revision"],
            "terminal": row["terminal"],
            "shipdate": row["shipdate"],
            "amount": row["amount"],
            "store": store,
            "region": region,
            "terminalversion": terminalversion,
            "storeversion": storeversion,
        }
        self.connection.execute(
            "INSERT INTO %s (docno, revision, terminal, shipdate, amount, "
            "store, region, terminalversion, storeversion) VALUES "
            "(%%(docno)s, %%(revision)s, %%(terminal)s, %%(shipdate)s, "
            "%%(amount)s, %%(store)s, %%(region)s, %%(terminalversion)s, "
            "%%(storeversion)s)" % self.documenttable,
            args,
        )
        self._applydelta(row["shipdate"], region, row["amount"])
        return args

    def publishreport(self, shipdate):
        """Publish the daily report for a shipment date.

        An immutable snapshot of the current totals and of the document
        lines behind them (with the revision, store, and region used) is
        stored and the date is closed: the report cannot be published
        again, and the ticket archive, if any, is sealed. Later
        corrections only update the current report, never the snapshot.

        Returns the id of the created snapshot.
        """
        self.connection.execute(
            "SELECT COUNT(*) FROM %s WHERE shipdate = %%(shipdate)s"
            % self.snapshottable,
            {"shipdate": shipdate},
        )
        if self.connection.fetchonetuple()[0]:
            raise ReportClosedError("The daily report for %s is closed" % (shipdate,))
        snapshotid = self._nextid(self.snapshottable, "snapshotid")
        self.connection.execute(
            "SELECT region, amount FROM %s WHERE shipdate = %%(shipdate)s"
            % self.reporttable,
            {"shipdate": shipdate},
        )
        for row in self.connection.rowfactory():
            self.connection.execute(
                "INSERT INTO %s (snapshotid, shipdate, region, amount) "
                "VALUES (%%(snapshotid)s, %%(shipdate)s, %%(region)s, "
                "%%(amount)s)" % self.snapshottable,
                {
                    "snapshotid": snapshotid,
                    "shipdate": shipdate,
                    "region": row["region"],
                    "amount": row["amount"],
                },
            )
        self.connection.execute(
            "SELECT docno, revision, terminal, store, region, amount "
            "FROM %s WHERE shipdate = %%(shipdate)s" % self.documenttable,
            {"shipdate": shipdate},
        )
        for row in self.connection.rowfactory():
            args = dict(row)
            args["snapshotid"] = snapshotid
            self.connection.execute(
                "INSERT INTO %s (snapshotid, docno, revision, terminal, "
                "store, region, amount) VALUES (%%(snapshotid)s, "
                "%%(docno)s, %%(revision)s, %%(terminal)s, %%(store)s, "
                "%%(region)s, %%(amount)s)" % self.snapshotlinetable,
                args,
            )
        if self.archive is not None:
            self.archive.seal()
        return snapshotid

    # Corrections

    def correctterminalassignment(self, terminal, store, effectivedate):
        """Backfill that a terminal is operated by a store from a date.

        The current version chain of the terminal is extended such that
        the terminal belongs to the given store from effectivedate on.
        Only stored documents for this terminal on the business dates
        where the assignment actually changed are read, and only
        documents whose attribution really changes are written back.

        Returns a BackfillResult.
        """
        return self._correctassignment(
            self.terminaldim,
            self.terminalvalueatt,
            terminal,
            store,
            effectivedate,
        )

    def moveterminalassignment(self, terminal, neweffectivedate):
        """Correct the effective date of a terminal's latest handover.

        The latest version of the terminal is moved to start at
        neweffectivedate and the surrounding versions are adjusted.
        Only stored documents for this terminal on the business dates
        where the assignment actually changed are read, and only
        documents whose attribution really changes are written back.

        Returns a BackfillResult.
        """
        return self._moveassignment(
            self.terminaldim, self.terminalvalueatt, terminal, neweffectivedate
        )

    def correctstoreregion(self, store, region, effectivedate):
        """Backfill that a store belongs to a region from a date.

        The current version chain of the store is extended such that
        the store belongs to the given region from effectivedate on.
        Only stored documents currently attributed to this store inside
        the affected effective range are read, and only documents whose
        attribution really changes are written back.

        Returns a BackfillResult.
        """
        return self._correctassignment(
            self.storedim, self.storevalueatt, store, region, effectivedate
        )

    def applyrevision(self, docno, revision, terminal, shipdate, amount):
        """Apply a higher revision of a stored document.

        The stored document is replaced by the new revision and its
        attribution is recomputed. The attribution and the daily report
        amounts are only written back if they actually change. If the
        given revision is not higher than the stored one, the revision
        is ignored and None is returned. Otherwise a BackfillResult is
        returned.
        """
        document = self._getdocument(docno)
        if document is None:
            raise ValueError("Unknown document: %r" % (docno,))
        if revision <= document["revision"]:
            return None
        store, region, terminalversion, storeversion = self._resolve(terminal, shipdate)
        result = BackfillResult(self._nextbatchid())
        result.scanned = 1
        self.connection.execute(
            "UPDATE %s SET revision = %%(revision)s, "
            "terminal = %%(terminal)s, shipdate = %%(shipdate)s, "
            "amount = %%(amount)s, terminalversion = %%(terminalversion)s, "
            "storeversion = %%(storeversion)s WHERE docno = %%(docno)s"
            % self.documenttable,
            {
                "docno": docno,
                "revision": revision,
                "terminal": terminal,
                "shipdate": shipdate,
                "amount": amount,
                "terminalversion": terminalversion,
                "storeversion": storeversion,
            },
        )
        attributionchanged = (store, region) != (
            document["store"],
            document["region"],
        )
        measureschanged = (shipdate, amount) != (
            document["shipdate"],
            document["amount"],
        )
        if attributionchanged or measureschanged:
            self._adddelta(
                result,
                document["shipdate"],
                document["region"],
                -document["amount"],
            )
            self._adddelta(result, shipdate, region, amount)
            self.connection.execute(
                "UPDATE %s SET store = %%(store)s, region = %%(region)s "
                "WHERE docno = %%(docno)s" % self.documenttable,
                {"docno": docno, "store": store, "region": region},
            )
        if attributionchanged:
            changed = dict(document)
            changed.update(
                {
                    "revision": revision,
                    "terminal": terminal,
                    "shipdate": shipdate,
                    "amount": amount,
                }
            )
            self._logchange(result, changed, store, region)
        self._flushdeltas(result)
        return result

    # Lookup of attributions, changes, and reports

    def attribution(self, docno):
        """Return the current stored attribution of a document.

        The returned dict holds docno, revision, terminal, shipdate,
        amount, store, and region. If the document is unknown, None is
        returned.
        """
        return self._getdocument(docno)

    def changehistory(self, docno=None):
        """Return the logged attribution changes, newest last.

        If docno is given, only changes of that document are returned.
        Each returned dict holds batchid, docno, revision, shipdate,
        amount, oldstore, newstore, oldregion, and newregion.
        """
        if docno is None:
            self.connection.execute(
                "SELECT batchid, docno, revision, shipdate, amount, "
                "oldstore, newstore, oldregion, newregion FROM %s "
                "ORDER BY changeid" % self.changelogtable
            )
        else:
            self.connection.execute(
                "SELECT batchid, docno, revision, shipdate, amount, "
                "oldstore, newstore, oldregion, newregion FROM %s "
                "WHERE docno = %%(docno)s ORDER BY changeid" % self.changelogtable,
                {"docno": docno},
            )
        return list(self.connection.rowfactory())

    def report(self, shipdate):
        """Return the current daily report for a date as region: amount."""
        self.connection.execute(
            "SELECT region, amount FROM %s WHERE shipdate = %%(shipdate)s"
            % self.reporttable,
            {"shipdate": shipdate},
        )
        return {row["region"]: row["amount"] for row in self.connection.rowfactory()}

    def snapshotreport(self, snapshotid):
        """Return a published daily report as region: amount."""
        self.connection.execute(
            "SELECT region, amount FROM %s "
            "WHERE snapshotid = %%(snapshotid)s" % self.snapshottable,
            {"snapshotid": snapshotid},
        )
        return {row["region"]: row["amount"] for row in self.connection.rowfactory()}

    def snapshotlines(self, snapshotid):
        """Return the document lines behind a published daily report.

        Each returned dict holds docno, revision, terminal, store,
        region, and amount as they were when the report was published.
        """
        self.connection.execute(
            "SELECT docno, revision, terminal, store, region, amount "
            "FROM %s WHERE snapshotid = %%(snapshotid)s ORDER BY docno"
            % self.snapshotlinetable,
            {"snapshotid": snapshotid},
        )
        return list(self.connection.rowfactory())

    # Internals: attribution resolution

    def _resolve(self, terminal, shipdate):
        terminalrow = self.terminaldim.lookuprowasof(
            {self.terminaldim.lookupatts[0]: terminal}, shipdate, (True, False)
        )
        store = terminalrow[self.terminalvalueatt]
        storerow = self.storedim.lookuprowasof(
            {self.storedim.lookupatts[0]: store}, shipdate, (True, False)
        )
        return (
            store,
            storerow[self.storevalueatt],
            terminalrow[self.terminaldim.key],
            storerow[self.storedim.key],
        )

    def _getdocument(self, docno):
        self.connection.execute(
            "SELECT docno, revision, terminal, shipdate, amount, store, "
            "region FROM %s WHERE docno = %%(docno)s" % self.documenttable,
            {"docno": docno},
        )
        row = self.connection.fetchone()
        if row.get("docno") is None:
            return None
        return row

    # Internals: corrections of the version chains

    def _correctassignment(self, dim, valueatt, lookupvalue, value, fromdate):
        before = self._versions(dim, valueatt, lookupvalue)
        if not before:
            raise ValueError("Unknown member %r of %s" % (lookupvalue, dim.name))
        latest = before[-1]
        if latest["value"] != value or latest["from"] != fromdate:
            if latest["from"] == fromdate:
                self._executeondim(
                    dim,
                    "UPDATE %s SET %s = %%(value)s WHERE %s = %%(key)s"
                    % (dim.name, valueatt, dim.key),
                    {"value": value, "key": latest["key"]},
                )
            else:
                if latest["from"] is not None and fromdate < latest["from"]:
                    raise ValueError(
                        "The effective date %s is before the latest "
                        "version's start %s; correct the date of the "
                        "latest handover instead" % (fromdate, latest["from"])
                    )
                self._executeondim(
                    dim,
                    "UPDATE %s SET %s = %%(to)s WHERE %s = %%(key)s"
                    % (dim.name, dim.toatt, dim.key),
                    {"to": fromdate, "key": latest["key"]},
                )
                self._executeondim(
                    dim,
                    "INSERT INTO %s (%s, %s, %s, %s, %s) VALUES "
                    "(%%(key)s, %%(lookup)s, %%(value)s, %%(from)s, %%(to)s)"
                    % (
                        dim.name,
                        dim.key,
                        dim.lookupatts[0],
                        valueatt,
                        dim.fromatt,
                        dim.toatt,
                    ),
                    {
                        "key": self._nextkey(dim),
                        "lookup": lookupvalue,
                        "value": value,
                        "from": fromdate,
                        "to": dim.maxto,
                    },
                )
        after = self._versions(dim, valueatt, lookupvalue)
        ranges = self._affectedranges(before, after)
        result = BackfillResult(self._nextbatchid())
        if ranges:
            where, args = self._rangefilter(
                "%s = %%(lookup)s" % self._documentfilteratt(dim),
                {"lookup": lookupvalue},
                ranges,
            )
            self._recompute(where, args, result)
        self._flushdeltas(result)
        return result

    def _moveassignment(self, dim, valueatt, lookupvalue, newfromdate):
        before = self._versions(dim, valueatt, lookupvalue)
        if not before:
            raise ValueError("Unknown member %r of %s" % (lookupvalue, dim.name))
        latest = before[-1]
        if latest["from"] is None:
            raise ValueError(
                "The member %r of %s has no handover to move" % (lookupvalue, dim.name)
            )
        if latest["from"] != newfromdate:
            kept = [
                v for v in before[:-1] if v["from"] is None or v["from"] < newfromdate
            ]
            dropped = [v for v in before[:-1] if v not in kept]
            for version in dropped:
                self._executeondim(
                    dim,
                    "DELETE FROM %s WHERE %s = %%(key)s" % (dim.name, dim.key),
                    {"key": version["key"]},
                )
            if kept:
                self._executeondim(
                    dim,
                    "UPDATE %s SET %s = %%(to)s WHERE %s = %%(key)s"
                    % (dim.name, dim.toatt, dim.key),
                    {"to": newfromdate, "key": kept[-1]["key"]},
                )
            self._executeondim(
                dim,
                "UPDATE %s SET %s = %%(from)s WHERE %s = %%(key)s"
                % (dim.name, dim.fromatt, dim.key),
                {"from": newfromdate, "key": latest["key"]},
            )
        after = self._versions(dim, valueatt, lookupvalue)
        ranges = self._affectedranges(before, after)
        result = BackfillResult(self._nextbatchid())
        if ranges:
            where, args = self._rangefilter(
                "%s = %%(lookup)s" % self._documentfilteratt(dim),
                {"lookup": lookupvalue},
                ranges,
            )
            self._recompute(where, args, result)
        self._flushdeltas(result)
        return result

    def _documentfilteratt(self, dim):
        if dim is self.terminaldim:
            return "terminal"
        else:
            return "store"

    def _versions(self, dim, valueatt, lookupvalue):
        self._executeondim(
            dim,
            "SELECT %s, %s, %s, %s FROM %s WHERE %s = %%(lookup)s"
            % (dim.key, dim.fromatt, dim.toatt, valueatt, dim.name, dim.lookupatts[0]),
            {"lookup": lookupvalue},
        )
        versions = [
            {
                "key": row[dim.key],
                "from": row[dim.fromatt],
                "to": row[dim.toatt],
                "value": row[valueatt],
            }
            for row in dim.targetconnection.rowfactory()
        ]
        # Sort in Python instead of using ORDER BY to get NULLS FIRST
        # for the fromatt independently of the used DBMS
        versions.sort(key=lambda v: (v["from"] is not None, v["from"] or ""))
        return versions

    @staticmethod
    def _affectedranges(before, after):
        """Find the [from, to) ranges where two version chains differ."""
        points = set()
        for versions in (before, after):
            for version in versions:
                points.add(version["from"])
                points.add(version["to"])
        points.discard(None)
        points = sorted(points)
        bounds = [None] + points + [None]
        ranges = []
        for low, high in zip(bounds, bounds[1:]):
            oldvalue = AttributionBackfill._valuein(before, low, high)
            newvalue = AttributionBackfill._valuein(after, low, high)
            if oldvalue != newvalue:
                ranges.append((low, high))
        return ranges

    @staticmethod
    def _valuein(versions, low, high):
        for version in versions:
            if low is None and version["from"] is not None:
                continue
            if (
                low is not None
                and version["from"] is not None
                and version["from"] > low
            ):
                continue
            if high is None and version["to"] is not None:
                continue
            if high is not None and version["to"] is not None and version["to"] < high:
                continue
            return version["value"]
        return None

    def _rangefilter(self, basecondition, args, ranges):
        clauses = []
        for index, (low, high) in enumerate(ranges):
            parts = []
            if low is not None:
                parts.append("shipdate >= %%(low%d)s" % index)
                args["low%d" % index] = low
            if high is not None:
                parts.append("shipdate < %%(high%d)s" % index)
                args["high%d" % index] = high
            clauses.append("(%s)" % (" AND ".join(parts) or "1 = 1"))
        where = "%s AND (%s)" % (basecondition, " OR ".join(clauses))
        return where, args

    # Internals: recomputation of the stored documents

    def _recompute(self, where, args, result):
        self.connection.execute(
            "SELECT docno, revision, terminal, shipdate, amount, store, "
            "region FROM %s WHERE %s" % (self.documenttable, where),
            args,
        )
        documents = list(self.connection.rowfactory())
        result.scanned += len(documents)
        for document in documents:
            store, region, terminalversion, storeversion = self._resolve(
                document["terminal"], document["shipdate"]
            )
            if (store, region) == (document["store"], document["region"]):
                continue
            self._adddelta(
                result,
                document["shipdate"],
                document["region"],
                -document["amount"],
            )
            self._adddelta(result, document["shipdate"], region, document["amount"])
            self.connection.execute(
                "UPDATE %s SET store = %%(store)s, region = %%(region)s, "
                "terminalversion = %%(terminalversion)s, "
                "storeversion = %%(storeversion)s "
                "WHERE docno = %%(docno)s" % self.documenttable,
                {
                    "docno": document["docno"],
                    "store": store,
                    "region": region,
                    "terminalversion": terminalversion,
                    "storeversion": storeversion,
                },
            )
            self._logchange(result, document, store, region)

    def _adddelta(self, result, shipdate, region, delta):
        if not delta:
            return
        key = (shipdate, region)
        result.reportdeltas[key] = result.reportdeltas.get(key, 0) + delta

    def _flushdeltas(self, result):
        # Write the netted deltas to the current report. Deltas that
        # cancel out (e.g., documents moving inside the same region)
        # are not written at all
        for (shipdate, region), delta in result.reportdeltas.items():
            if delta:
                self._applydelta(shipdate, region, delta)
        result.reportdeltas = {
            key: delta for key, delta in result.reportdeltas.items() if delta
        }

    def _applydelta(self, shipdate, region, delta):
        if not delta:
            return
        self.connection.execute(
            "SELECT amount FROM %s WHERE shipdate = %%(shipdate)s "
            "AND region = %%(region)s" % self.reporttable,
            {"shipdate": shipdate, "region": region},
        )
        row = self.connection.fetchonetuple()
        if row[0] is None:
            self.connection.execute(
                "INSERT INTO %s (shipdate, region, amount) VALUES "
                "(%%(shipdate)s, %%(region)s, %%(amount)s)" % self.reporttable,
                {"shipdate": shipdate, "region": region, "amount": delta},
            )
        else:
            self.connection.execute(
                "UPDATE %s SET amount = %%(amount)s "
                "WHERE shipdate = %%(shipdate)s AND region = %%(region)s"
                % self.reporttable,
                {
                    "shipdate": shipdate,
                    "region": region,
                    "amount": row[0] + delta,
                },
            )

    def _logchange(self, result, document, newstore, newregion):
        change = {
            "changeid": self._nextid(self.changelogtable, "changeid"),
            "batchid": result.batchid,
            "docno": document["docno"],
            "revision": document["revision"],
            "shipdate": document["shipdate"],
            "amount": document["amount"],
            "oldstore": document["store"],
            "newstore": newstore,
            "oldregion": document["region"],
            "newregion": newregion,
        }
        self.connection.execute(
            "INSERT INTO %s (changeid, batchid, docno, revision, shipdate, "
            "amount, oldstore, newstore, oldregion, newregion) VALUES "
            "(%%(changeid)s, %%(batchid)s, %%(docno)s, %%(revision)s, "
            "%%(shipdate)s, %%(amount)s, %%(oldstore)s, %%(newstore)s, "
            "%%(oldregion)s, %%(newregion)s)" % self.changelogtable,
            change,
        )
        del change["changeid"]
        result.changed.append(change)

    # Internals: small helpers

    def _executeondim(self, dim, sql, args):
        dim.targetconnection.execute(sql, args)

    def _nextkey(self, dim):
        self._executeondim(
            dim,
            "SELECT COALESCE(MAX(%s), 0) + 1 FROM %s" % (dim.key, dim.name),
            {},
        )
        return dim.targetconnection.fetchonetuple()[0]

    def _nextid(self, table, column):
        self.connection.execute(
            "SELECT COALESCE(MAX(%s), 0) + 1 FROM %s" % (column, table)
        )
        return self.connection.fetchonetuple()[0]

    def _nextbatchid(self):
        self.connection.execute(
            "SELECT COALESCE(MAX(batchid), 0) + 1 FROM %s" % self.changelogtable
        )
        return self.connection.fetchonetuple()[0]
