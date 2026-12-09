# Copyright (c) 2023, Aalborg University (pygrametl@cs.aau.dk)
# All rights reserved.

# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided in source and binary forms, with or
# without modification, are permitted provided that the following conditions are
# met:

# - Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.

# - Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.

# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

import unittest
from datetime import date

import pygrametl
import pygrametl.drawntabletesting as dtt
from pygrametl.tables import FactTable, HistoricalCorrectionDimension
from tests import utilities


def d(value):
    return date.fromisoformat(value)


class HistoricalCorrectionDimensionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        utilities.ensure_default_connection_wrapper()
        cls.dimension_table = dtt.Table(
            "customeraddress",
            """
        | addrkey:int (pk) | cid:int | address:varchar | validfrom:varchar | validto:varchar | approvalno:int | lineage:varchar | source:varchar | version:int |
        | ---------------- | ------- | --------------- | ----------------- | --------------- | -------------- | --------------- | -------------- | ----------- |
        """,
        )
        cls.fact_table = dtt.Table(
            "shipment",
            """
        | shipid:int (pk) | cid:int | day:varchar | addrkey:int | scope:varchar |
        | --------------- | ------- | ----------- | ----------- | ------------- |
        """,
        )

    def setUp(self):
        utilities.ensure_default_connection_wrapper()
        self.connection_wrapper = pygrametl.getdefaulttargetconnection()
        self.dimension_table.reset()
        self.fact_table.reset()
        self.cid = 42
        self.other_cid = 99
        self.dim = HistoricalCorrectionDimension(
            name=self.dimension_table.name,
            key="addrkey",
            attributes=[
                "cid",
                "address",
                "validfrom",
                "validto",
                "approvalno",
                "lineage",
                "source",
                "version",
            ],
            lookupatts=["cid"],
            validfromatt="validfrom",
            validtoatt="validto",
            approvalatt="approvalno",
            lineageatt="lineage",
            sourceatt="source",
            versionatt="version",
            factdateatt="day",
            factscopeatt="scope",
        )
        self.facts = FactTable(
            name=self.fact_table.name,
            keyrefs=["shipid", "cid", "day", "addrkey", "scope"],
        )

    @classmethod
    def tearDownClass(cls):
        utilities.close_default_connection_wrapper()

    def dimension_rows(self, cid=None):
        if cid is None:
            self.connection_wrapper.execute(
                "SELECT addrkey, cid, address, validfrom, validto, "
                "approvalno, lineage, source, version "
                "FROM customeraddress ORDER BY validfrom, lineage, addrkey"
            )
        else:
            self.connection_wrapper.execute(
                "SELECT addrkey, cid, address, validfrom, validto, "
                "approvalno, lineage, source, version "
                "FROM customeraddress WHERE cid = %(cid)s "
                "ORDER BY validfrom, lineage, addrkey",
                {"cid": cid},
            )
        return list(self.connection_wrapper.fetchalltuples())

    def fact_rows(self):
        self.connection_wrapper.execute(
            "SELECT shipid, cid, day, addrkey, scope "
            "FROM shipment ORDER BY shipid"
        )
        return list(self.connection_wrapper.fetchalltuples())

    def current_versions(self, cid):
        return [
            row
            for row in self.dim.versions({"cid": cid})
            if row["lineage"] == HistoricalCorrectionDimension.currentmarker
        ]

    def assert_disjoint_intervals(self, cid):
        versions = sorted(self.current_versions(cid), key=lambda row: row["validfrom"])
        for earlier, later in zip(versions, versions[1:]):
            self.assertLess(earlier["validto"], later["validfrom"])

    def test_constructor_requires_versioning_attributes(self):
        with self.assertRaises(ValueError):
            HistoricalCorrectionDimension(
                name="customeraddress",
                key="addrkey",
                attributes=["cid", "address"],
                lookupatts=["cid"],
                validfromatt="validfrom",
                validtoatt="validto",
                approvalatt="approvalno",
                lineageatt="lineage",
            )

    def test_independent_signoffs_are_frozen_and_idempotent(self):
        first = self.dim.signoff(
            {"cid": self.cid, "address": "B"},
            d("2024-01-01"),
            approvalno=10,
            source="mon-doc",
        )
        second = self.dim.signoff(
            {"cid": self.cid, "address": "B"},
            d("2024-01-01"),
            approvalno=10,
            source="mon-doc",
        )
        self.connection_wrapper.commit()
        self.assertEqual(first, second)
        rows = self.dimension_rows(self.cid)
        self.assertEqual(1, len(rows))
        self.assertEqual(
            HistoricalCorrectionDimension.independentmarker, rows[0][6]
        )

    def test_narrative_two_corrections_with_facts_and_lineages(self):
        monday = self.dim.signoff(
            {"cid": self.cid, "address": "B"},
            d("2024-01-01"),
            approvalno=10,
            source="mon-doc",
        )
        friday = self.dim.signoff(
            {"cid": self.cid, "address": "B"},
            d("2024-01-05"),
            approvalno=11,
            source="fri-doc",
        )

        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=100,
                source="original",
            )
        wednesday_old = self.dim.keyasof({"cid": self.cid}, d("2024-01-03"))

        for shipid, day, key, scope in [
            (1, "2024-01-01", monday, "independent"),
            (2, "2024-01-02", wednesday_old, "current"),
            (3, "2024-01-03", wednesday_old, "current"),
            (4, "2024-01-04", wednesday_old, "current"),
            (5, "2024-01-05", friday, "independent"),
        ]:
            self.facts.insert(
                {
                    "shipid": shipid,
                    "cid": self.cid,
                    "day": day,
                    "addrkey": key,
                    "scope": scope,
                }
            )
        self.connection_wrapper.commit()

        # First correction: Tuesday-Thursday become address C.
        with self.dim.correction():
            first_keys = self.dim.applycorrection(
                {"cid": self.cid, "address": "C"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=200,
                source="correction-1",
            )
        self.assertEqual(1, len(first_keys))

        # Re-sending the same approved document changes nothing.
        with self.dim.correction():
            self.assertEqual(
                [],
                self.dim.applycorrection(
                    {"cid": self.cid, "address": "C"},
                    d("2024-01-02"),
                    d("2024-01-04"),
                    approvalno=200,
                    source="correction-1",
                ),
            )

        # Second correction: only Wednesday becomes address D.
        with self.dim.correction():
            second_keys = self.dim.applycorrection(
                {"cid": self.cid, "address": "D"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=300,
                source="correction-2",
            )
        self.assertEqual(1, len(second_keys))

        def address_on(day):
            return self.dim.getbykey(
                self.dim.keyasof({"cid": self.cid}, day)
            )["address"]

        self.assertEqual("C", address_on(d("2024-01-02")))
        self.assertEqual("D", address_on(d("2024-01-03")))
        self.assertEqual("C", address_on(d("2024-01-04")))
        self.assertEqual("B", self.dim.getbykey(monday)["address"])
        self.assertEqual("B", self.dim.getbykey(friday)["address"])
        self.assert_disjoint_intervals(self.cid)

        # The replaced A row is frozen (not deleted): it keeps its surrogate
        # key, its original interval, and its values.
        superseded = self.dim.supersededversions({"cid": self.cid})
        original = [row for row in superseded if row["approvalno"] == 100]
        self.assertEqual(1, len(original))
        self.assertEqual(wednesday_old, original[0]["addrkey"])
        self.assertEqual(d("2024-01-02"), original[0]["validfrom"])
        self.assertEqual(d("2024-01-04"), original[0]["validto"])
        self.assertEqual(
            HistoricalCorrectionDimension.supersededmarker,
            original[0]["lineage"],
        )

        # Signed facts are immutable: by default none of the foreign keys move,
        # so the already signed shipments keep resolving to the old address A
        # while independent sign-offs keep their own keys.
        facts = {row[0]: row for row in self.fact_rows()}
        for shipid in (2, 3, 4):
            self.assertEqual(wednesday_old, facts[shipid][3])
            self.assertEqual("A", self.dim.getbykey(facts[shipid][3])["address"])
        self.assertEqual(monday, facts[1][3])
        self.assertEqual(friday, facts[5][3])

        # Each current version exposes its real interval, approval, and source.
        wednesday = self.dim.versionsasof({"cid": self.cid}, d("2024-01-03"))
        current_wednesday = [
            row for row in wednesday
            if row["lineage"] == HistoricalCorrectionDimension.currentmarker
        ]
        self.assertEqual(1, len(current_wednesday))
        self.assertEqual(d("2024-01-03"), current_wednesday[0]["validfrom"])
        self.assertEqual(d("2024-01-03"), current_wednesday[0]["validto"])
        self.assertEqual(300, current_wednesday[0]["approvalno"])
        self.assertEqual("correction-2", current_wednesday[0]["source"])

        # Restatement is explicit and scoped to the document's day range. Only
        # current-scope facts move, and each moves to its own business day.
        with self.dim.correction():
            self.dim.repointfacts(self.facts, d("2024-01-02"), d("2024-01-04"))
        facts = {row[0]: row for row in self.fact_rows()}
        self.assertEqual(monday, facts[1][3])
        self.assertEqual(friday, facts[5][3])
        self.assertEqual("C", self.dim.getbykey(facts[2][3])["address"])
        self.assertEqual("D", self.dim.getbykey(facts[3][3])["address"])
        self.assertEqual("C", self.dim.getbykey(facts[4][3])["address"])

    def test_rollback_keeps_confirmed_versions_readable(self):
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=100,
                source="original",
            )
        confirmed = self.dimension_rows(self.cid)

        with self.assertRaises(RuntimeError):
            with self.dim.correction():
                self.dim.applycorrection(
                    {"cid": self.cid, "address": "Z"},
                    d("2024-01-03"),
                    d("2024-01-03"),
                    approvalno=400,
                    source="interrupted",
                )
                raise RuntimeError("interrupted document")

        self.assertEqual(confirmed, self.dimension_rows(self.cid))
        self.assertEqual(
            "A",
            self.dim.getbykey(
                self.dim.keyasof({"cid": self.cid}, d("2024-01-03"))
            )["address"],
        )

    def test_higher_approval_governs_independently_of_arrival_order(self):
        # A high-approval Wednesday correction is confirmed first.
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "D"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=300,
                source="high",
            )
        # A lower approval for the same day arrives afterwards and is ignored.
        with self.dim.correction():
            created = self.dim.applycorrection(
                {"cid": self.cid, "address": "Q"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=250,
                source="late-low",
            )
        self.assertEqual([], created)
        self.assertEqual(
            "D",
            self.dim.getbykey(
                self.dim.keyasof({"cid": self.cid}, d("2024-01-03"))
            )["address"],
        )

        # A still higher approval does replace the Wednesday value while the
        # surrounding days remain governed by their own documents.
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "E"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=400,
                source="higher",
            )
        self.assertEqual(
            "E",
            self.dim.getbykey(
                self.dim.keyasof({"cid": self.cid}, d("2024-01-03"))
            )["address"],
        )
        self.assert_disjoint_intervals(self.cid)

    def test_correction_is_scoped_to_one_member_and_its_facts(self):
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=100,
                source="original-42",
            )
            self.dim.applycorrection(
                {"cid": self.other_cid, "address": "X"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=100,
                source="original-99",
            )
        other_key = self.dim.keyasof({"cid": self.other_cid}, d("2024-01-03"))
        self.facts.insert(
            {
                "shipid": 1,
                "cid": self.other_cid,
                "day": "2024-01-03",
                "addrkey": other_key,
                "scope": "current",
            }
        )
        self.connection_wrapper.commit()
        other_before = self.dimension_rows(self.other_cid)
        other_fact_before = self.fact_rows()

        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "C"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=200,
                source="only-customer-42",
            )

        self.assertEqual(other_before, self.dimension_rows(self.other_cid))
        self.assertEqual(other_fact_before, self.fact_rows())

    def test_namemapping_is_supported(self):
        with self.dim.correction():
            self.dim.applycorrection(
                {"customer": self.cid, "town": "A"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=100,
                source="mapped",
                namemapping={"cid": "customer", "address": "town"},
            )
        self.assertEqual(
            "A",
            self.dim.getbykey(
                self.dim.keyasof(
                    {"customer": self.cid},
                    d("2024-01-03"),
                    namemapping={"cid": "customer"},
                )
            )["address"],
        )

    def test_invalid_interval_is_rejected(self):
        with self.assertRaises(ValueError):
            self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-04"),
                d("2024-01-02"),
                approvalno=100,
                source="bad-interval",
            )

    def _seed_original_with_facts(self):
        monday = self.dim.signoff(
            {"cid": self.cid, "address": "B"},
            d("2024-01-01"),
            approvalno=10,
            source="mon-doc",
        )
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=100,
                source="original",
            )
        old_key = self.dim.keyasof({"cid": self.cid}, d("2024-01-03"))
        for shipid, day, key, scope in [
            (1, "2024-01-01", monday, "independent"),
            (2, "2024-01-02", old_key, "current"),
            (3, "2024-01-03", old_key, "current"),
            (4, "2024-01-04", old_key, "current"),
        ]:
            self.facts.insert(
                {
                    "shipid": shipid,
                    "cid": self.cid,
                    "day": day,
                    "addrkey": key,
                    "scope": scope,
                }
            )
        self.connection_wrapper.commit()
        return monday, old_key

    def test_superseded_versions_keep_surrogate_keys_and_intervals(self):
        _monday, old_key = self._seed_original_with_facts()
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "C"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=200,
                source="correction-1",
            )

        superseded = self.dim.supersededversions({"cid": self.cid})
        self.assertEqual(1, len(superseded))
        self.assertEqual(old_key, superseded[0]["addrkey"])
        self.assertEqual("A", superseded[0]["address"])
        self.assertEqual(d("2024-01-02"), superseded[0]["validfrom"])
        self.assertEqual(d("2024-01-04"), superseded[0]["validto"])
        # The frozen row still resolves through the original surrogate key.
        self.assertEqual("A", self.dim.getbykey(old_key)["address"])

    def test_repointfacts_only_touches_current_scope_in_range(self):
        monday, old_key = self._seed_original_with_facts()
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "C"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=200,
                source="correction-1",
            )
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "D"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=300,
                source="correction-2",
            )

        # Restating Wednesday only leaves Tuesday and Thursday on their keys.
        with self.dim.correction():
            self.dim.repointfacts(self.facts, d("2024-01-03"), d("2024-01-03"))
        facts = {row[0]: row for row in self.fact_rows()}
        self.assertEqual(monday, facts[1][3])
        self.assertEqual(old_key, facts[2][3])
        self.assertEqual("D", self.dim.getbykey(facts[3][3])["address"])
        self.assertEqual(old_key, facts[4][3])

    def test_applycorrection_repoints_facts_in_one_transaction(self):
        _monday, _old_key = self._seed_original_with_facts()
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "C"},
                d("2024-01-02"),
                d("2024-01-04"),
                approvalno=200,
                source="correction-1",
                facttables=(self.facts,),
            )
        facts = {row[0]: row for row in self.fact_rows()}
        for shipid in (2, 3, 4):
            self.assertEqual(
                "C", self.dim.getbykey(facts[shipid][3])["address"]
            )
        # Independent facts are never re-pointed even when in the same range.
        self.assertEqual(
            "B", self.dim.getbykey(facts[1][3])["address"]
        )

    def test_resend_after_supersession_is_still_a_noop(self):
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=200,
                source="first",
            )
        with self.dim.correction():
            self.dim.applycorrection(
                {"cid": self.cid, "address": "D"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=300,
                source="second",
            )
        # Approval 200's version is now superseded, but its document must not
        # be applied a second time.
        before = self.dimension_rows(self.cid)
        with self.dim.correction():
            result = self.dim.applycorrection(
                {"cid": self.cid, "address": "A"},
                d("2024-01-03"),
                d("2024-01-03"),
                approvalno=200,
                source="first",
            )
        self.assertEqual([], result)
        self.assertEqual(before, self.dimension_rows(self.cid))


if __name__ == "__main__":
    unittest.main()
