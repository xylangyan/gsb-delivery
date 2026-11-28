import unittest

import pygrametl
from pygrametl.backfill import (
    ArchiveClosedError,
    AttributionBackfill,
    ReportClosedError,
    TicketArchive,
)
from pygrametl.tables import SlowlyChangingDimension
from tests import utilities


class AttributionBackfillTest(unittest.TestCase):
    def setUp(self):
        # A dedicated connection is used such that this test does not
        # interfere with other tests through the default connection
        self.connection = pygrametl.ConnectionWrapper(utilities.get_connection())
        self.connection.execute(
            "CREATE TABLE terminal_dim ("
            "terminalid INTEGER PRIMARY KEY, terminal TEXT, store TEXT, "
            "validfrom TEXT, validto TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE store_dim ("
            "storeid INTEGER PRIMARY KEY, store TEXT, region TEXT, "
            "validfrom TEXT, validto TEXT)"
        )
        self.terminaldim = SlowlyChangingDimension(
            name="terminal_dim",
            key="terminalid",
            attributes=["terminal", "store", "validfrom", "validto"],
            lookupatts=["terminal"],
            fromatt="validfrom",
            toatt="validto",
            targetconnection=self.connection,
        )
        self.storedim = SlowlyChangingDimension(
            name="store_dim",
            key="storeid",
            attributes=["store", "region", "validfrom", "validto"],
            lookupatts=["store"],
            fromatt="validfrom",
            toatt="validto",
            targetconnection=self.connection,
        )
        # Initially K and M belong to store Jia, L to store Yi, and both
        # stores belong to region Huadong
        for key, terminal, store in ((1, "K", "Jia"), (2, "M", "Jia"), (3, "L", "Yi")):
            self.connection.execute(
                "INSERT INTO terminal_dim "
                "(terminalid, terminal, store, validfrom, validto) "
                "VALUES (%(key)s, %(terminal)s, %(store)s, NULL, NULL)",
                {"key": key, "terminal": terminal, "store": store},
            )
        for key, store, region in ((1, "Jia", "Huadong"), (2, "Yi", "Huadong")):
            self.connection.execute(
                "INSERT INTO store_dim "
                "(storeid, store, region, validfrom, validto) "
                "VALUES (%(key)s, %(store)s, %(region)s, NULL, NULL)",
                {"key": key, "store": store, "region": region},
            )
        self.archive = TicketArchive()
        self.backfill = AttributionBackfill(
            self.terminaldim,
            self.storedim,
            connection=self.connection,
            archive=self.archive,
        )
        self.backfill.createtables()
        documents = [
            {
                "docno": "t",
                "revision": 1,
                "terminal": "K",
                "shipdate": "2026-01-19",
                "amount": 6,
            },
            {
                "docno": "p",
                "revision": 1,
                "terminal": "K",
                "shipdate": "2026-02-01",
                "amount": 10,
            },
            {
                "docno": "q",
                "revision": 1,
                "terminal": "L",
                "shipdate": "2026-02-01",
                "amount": 10,
            },
            {
                "docno": "r",
                "revision": 1,
                "terminal": "M",
                "shipdate": "2026-02-01",
                "amount": 7,
            },
            {
                "docno": "s",
                "revision": 1,
                "terminal": "K",
                "shipdate": "2026-02-03",
                "amount": 4,
            },
        ]
        for document in documents:
            self.archive.deposit(document)
            self.backfill.loaddocument(document)
        self.snapshots = {}
        for shipdate in ("2026-01-19", "2026-02-01", "2026-02-03"):
            self.snapshots[shipdate] = self.backfill.publishreport(shipdate)
        self.connection.commit()

    def tearDown(self):
        self.connection.close()

    def test_initial_load_and_published_reports(self):
        backfill = self.backfill
        self.assertEqual({"Huadong": 27}, backfill.report("2026-02-01"))
        self.assertEqual({"Huadong": 6}, backfill.report("2026-01-19"))
        self.assertEqual({"Huadong": 4}, backfill.report("2026-02-03"))
        self.assertEqual("Jia", backfill.attribution("p")["store"])
        self.assertEqual("Yi", backfill.attribution("q")["store"])
        self.assertEqual("Jia", backfill.attribution("r")["store"])
        self.assertEqual("Jia", backfill.attribution("s")["store"])
        self.assertEqual("Jia", backfill.attribution("t")["store"])
        # The books are closed: the originals stay in the sealed archive
        self.assertTrue(self.archive.sealed)
        self.assertRaises(ArchiveClosedError, self.archive.open)
        # A closed report cannot be published again
        self.assertRaises(ReportClosedError, backfill.publishreport, "2026-02-01")

    def test_terminal_handover_backfill(self):
        # K and L are backfilled as swapped between the stores from 2/1
        resultk = self.backfill.correctterminalassignment("K", "Yi", "2026-02-01")
        resultl = self.backfill.correctterminalassignment("L", "Jia", "2026-02-01")
        # The Huadong total for 2/1 is unchanged, but p and q changed store
        self.assertEqual({"Huadong": 27}, self.backfill.report("2026-02-01"))
        self.assertEqual("Yi", self.backfill.attribution("p")["store"])
        self.assertEqual("Jia", self.backfill.attribution("q")["store"])
        self.assertEqual("Yi", self.backfill.attribution("s")["store"])
        # The amounts cancel out, but the changes are logged per document
        self.assertEqual({}, resultk.reportdeltas)
        self.assertEqual({}, resultl.reportdeltas)
        changedk = {c["docno"] for c in resultk.changed}
        changedl = {c["docno"] for c in resultl.changed}
        self.assertEqual({"p", "s"}, changedk)
        self.assertEqual({"q"}, changedl)
        history = {
            c["docno"]: (c["oldstore"], c["newstore"])
            for c in self.backfill.changehistory()
        }
        self.assertEqual(("Jia", "Yi"), history["p"])
        self.assertEqual(("Yi", "Jia"), history["q"])
        # t is before the handover and was not even read
        self.assertNotIn("t", history)
        self.assertEqual(2, resultk.scanned)  # p and s, not t

    def test_document_revision_keeps_attribution(self):
        self.backfill.correctterminalassignment("K", "Yi", "2026-02-01")
        self.backfill.correctterminalassignment("L", "Jia", "2026-02-01")
        # A higher revision of r only changes the terminal from M to L
        result = self.backfill.applyrevision("r", 2, "L", "2026-02-01", 7)
        self.assertEqual([], result.changed)
        self.assertEqual({}, result.reportdeltas)
        attribution = self.backfill.attribution("r")
        self.assertEqual("L", attribution["terminal"])
        self.assertEqual(2, attribution["revision"])
        self.assertEqual("Jia", attribution["store"])
        self.assertEqual({"Huadong": 27}, self.backfill.report("2026-02-01"))
        # An old revision is ignored
        self.assertIsNone(self.backfill.applyrevision("r", 1, "M", "2026-02-01", 7))
        # The report published before the revision still shows r from M
        lines = {
            line["docno"]: line
            for line in self.backfill.snapshotlines(self.snapshots["2026-02-01"])
        }
        self.assertEqual("M", lines["r"]["terminal"])
        self.assertEqual(1, lines["r"]["revision"])
        self.assertEqual("Jia", lines["r"]["store"])
        self.assertEqual("Huadong", lines["r"]["region"])

    def test_store_region_backfill(self):
        self.backfill.correctterminalassignment("K", "Yi", "2026-02-01")
        self.backfill.correctterminalassignment("L", "Jia", "2026-02-01")
        self.backfill.applyrevision("r", 2, "L", "2026-02-01", 7)
        # Jia is backfilled to belong to Huabei from 1/20
        result = self.backfill.correctstoreregion("Jia", "Huabei", "2026-01-20")
        self.assertEqual(
            {"Huabei": 17, "Huadong": 10},
            self.backfill.report("2026-02-01"),
        )
        # The change comes from q and r; t is before 1/20 and stays put
        self.assertEqual({"q", "r"}, {c["docno"] for c in result.changed})
        self.assertEqual(2, result.scanned)  # q and r, not t
        self.assertEqual("Huadong", self.backfill.attribution("t")["region"])
        self.assertEqual("Huabei", self.backfill.attribution("q")["region"])
        self.assertEqual("Huabei", self.backfill.attribution("r")["region"])
        self.assertEqual(
            {("2026-02-01", "Huabei"): 17, ("2026-02-01", "Huadong"): -17},
            result.reportdeltas,
        )

    def test_handover_date_correction(self):
        self.backfill.correctterminalassignment("K", "Yi", "2026-02-01")
        self.backfill.correctterminalassignment("L", "Jia", "2026-02-01")
        self.backfill.applyrevision("r", 2, "L", "2026-02-01", 7)
        self.backfill.correctstoreregion("Jia", "Huabei", "2026-01-20")
        # The swap of K and L is corrected to have happened on 2/3
        resultk = self.backfill.moveterminalassignment("K", "2026-02-03")
        resultl = self.backfill.moveterminalassignment("L", "2026-02-03")
        self.assertEqual(
            {"Huabei": 10, "Huadong": 17},
            self.backfill.report("2026-02-01"),
        )
        # p is back at Jia while q and r now belong to Yi
        self.assertEqual("Jia", self.backfill.attribution("p")["store"])
        self.assertEqual("Huabei", self.backfill.attribution("p")["region"])
        self.assertEqual("Yi", self.backfill.attribution("q")["store"])
        self.assertEqual("Huadong", self.backfill.attribution("q")["region"])
        self.assertEqual("Yi", self.backfill.attribution("r")["store"])
        self.assertEqual("Huadong", self.backfill.attribution("r")["region"])
        # This correction gives the attribution changes of p, q, and r
        self.assertEqual({"p"}, {c["docno"] for c in resultk.changed})
        self.assertEqual({"q", "r"}, {c["docno"] for c in resultl.changed})
        # s is on 2/3 where the assignment did not change: it was not
        # even read, and the stored results of s and t are not rewritten
        self.assertEqual(1, resultk.scanned)  # only p
        self.assertEqual(2, resultl.scanned)  # only q and r
        self.assertEqual("Yi", self.backfill.attribution("s")["store"])
        self.assertEqual("Huadong", self.backfill.attribution("s")["region"])
        self.assertEqual("Jia", self.backfill.attribution("t")["store"])
        self.assertEqual("Huadong", self.backfill.attribution("t")["region"])
        self.assertEqual(
            {"p", "q", "r"},
            {c["docno"] for c in resultk.changed + resultl.changed},
        )
        # The report published before r's revision still shows r from M
        lines = {
            line["docno"]: line
            for line in self.backfill.snapshotlines(self.snapshots["2026-02-01"])
        }
        self.assertEqual("M", lines["r"]["terminal"])
        self.assertEqual(1, lines["r"]["revision"])
        self.assertEqual(
            {"Huadong": 27},
            self.backfill.snapshotreport(self.snapshots["2026-02-01"]),
        )


class CoexistenceTest(unittest.TestCase):
    """Jobs not using the backfill layer keep using scdensure and
    lookuprowasof on the dimensions as usual."""

    def setUp(self):
        self.connection = pygrametl.ConnectionWrapper(utilities.get_connection())
        self.connection.execute(
            "CREATE TABLE plain_dim ("
            "id INTEGER PRIMARY KEY, terminal TEXT, store TEXT, "
            "validfrom TEXT, validto TEXT)"
        )
        self.dim = SlowlyChangingDimension(
            name="plain_dim",
            key="id",
            attributes=["terminal", "store", "validfrom", "validto"],
            lookupatts=["terminal"],
            fromatt="validfrom",
            toatt="validto",
            srcdateatt="effectivedate",
            targetconnection=self.connection,
        )

    def tearDown(self):
        self.connection.close()

    def test_scdensure_and_lookuprowasof_still_work(self):
        row = {"terminal": "K", "store": "Jia", "effectivedate": "2026-01-01"}
        self.dim.scdensure(row)
        row = {"terminal": "K", "store": "Yi", "effectivedate": "2026-02-01"}
        self.dim.scdensure(row)
        asof = self.dim.lookuprowasof({"terminal": "K"}, "2026-01-15", (True, False))
        self.assertEqual("Jia", asof["store"])
        asof = self.dim.lookuprowasof({"terminal": "K"}, "2026-02-01", (True, False))
        self.assertEqual("Yi", asof["store"])


if __name__ == "__main__":
    unittest.main()
