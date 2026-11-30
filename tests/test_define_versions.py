"""Multi-version Define-XML inventory tests.

These cover the contract that the single-version tables cannot express:

* two metadata versions stay in separate inventories, so a reused OID keeps
  each version's ``DataType``;
* a ``WhereClauseDef`` OID reused across versions keeps each version's
  conditions, and a change to one version leaves the other untouched;
* the same ``ItemDef`` may be shared by two datasets while each dataset's
  ``ItemRef`` carries a different ``WhereClauseRef``;
* a ``WhereClauseRef`` with no target in its own version is reported at the
  reference location and is never filled in from another version;
* the existing single-version flatten/read/write API is unchanged.
"""
import os
import tempfile
from unittest import TestCase

import odmlib.define_2_1.model as DEF
from odmlib.dataset_json_1_1 import DefineBuilder, DefineFlattener
from odmlib.dataset_json_1_1.define_inventory import (
    ITEM_REF_WHERE_CLAUSE_TABLE,
    WhereClauseReferenceIssue,
    find_unresolved_where_clause_refs,
)


def _range_check(item_oid, value):
    return DEF.RangeCheck(
        Comparator="EQ", SoftHard="Soft", ItemOID=item_oid,
        CheckValue=[DEF.CheckValue(_content=value)],
    )


def _where_clause(oid, item_oid, value):
    return DEF.WhereClauseDef(OID=oid, RangeCheck=[_range_check(item_oid, value)])


def _item_group(oid, item_refs):
    return DEF.ItemGroupDef(
        OID=oid, Name=oid, Repeating="No", Structure="One record per subject",
        leaf=DEF.leaf(ID=f"LF.{oid}", href=f"{oid}.xpt",
                      title=DEF.title(_content=oid)),
        ItemRef=item_refs,
    )


def _item_ref(item_oid, where_clause_oids=()):
    return DEF.ItemRef(
        ItemOID=item_oid, Mandatory="No", OrderNumber=1,
        WhereClauseRef=[DEF.WhereClauseRef(WhereClauseOID=w)
                        for w in where_clause_oids],
    )


def _define(version_oid, item_defs, where_clauses, item_groups,
            item_defs_extra=None, value_list_defs=None):
    mdv = DEF.MetaDataVersion(
        OID=version_oid, Name=version_oid, DefineVersion="2.1.0",
        WhereClauseDef=list(where_clauses),
        ValueListDef=list(value_list_defs or []),
        ItemGroupDef=list(item_groups),
        ItemDef=list(item_defs) + list(item_defs_extra or []),
    )
    return DEF.ODM(
        FileType="Snapshot", FileOID=f"F.{version_oid}",
        CreationDateTime="2026-01-01T00:00:00", ODMVersion="1.3.2",
        Context="Submission",
        Study=DEF.Study(
            OID="S.1",
            GlobalVariables=DEF.GlobalVariables(
                StudyName=DEF.StudyName(_content="Study"),
                StudyDescription=DEF.StudyDescription(_content="Study"),
                ProtocolName=DEF.ProtocolName(_content="P1"),
            ),
            MetaDataVersion=mdv,
        ),
    )


class TestSharedResultAcrossDatasets(TestCase):
    """Two datasets share one RESULT ItemDef; each quals it differently."""

    def _versions(self):
        shared = DEF.ItemDef(OID="IT.RESULT", Name="RESULT", DataType="text",
                             Length=40)
        # v1: A and B both qualify RESULT, but with different conditions.
        v1 = _define(
            "MDV.1",
            item_defs=[shared],
            where_clauses=[
                _where_clause("WC.A", "IT.RESULT", "A"),
                _where_clause("WC.B", "IT.RESULT", "B"),
            ],
            item_groups=[
                _item_group("IG.A", [_item_ref("IT.RESULT", ["WC.A"])]),
                _item_group("IG.B", [_item_ref("IT.RESULT", ["WC.B"])]),
            ],
        )
        # v2: same RESULT OID but integer, and only A's condition changes.
        v2 = _define(
            "MDV.2",
            item_defs=[DEF.ItemDef(OID="IT.RESULT", Name="RESULT",
                                   DataType="integer", Length=8)],
            where_clauses=[
                _where_clause("WC.A", "IT.RESULT", "A2"),
                _where_clause("WC.B", "IT.RESULT", "B"),
            ],
            item_groups=[
                _item_group("IG.A", [_item_ref("IT.RESULT", ["WC.A"])]),
                _item_group("IG.B", [_item_ref("IT.RESULT", ["WC.B"])]),
            ],
        )
        return v1, v2

    def test_type_is_scoped_per_version(self):
        v1, v2 = self._versions()
        inventory = DefineFlattener.flatten_versions({"v1": v1, "v2": v2})
        rebuilt = DefineBuilder(inventory).build_versions()

        def result_type(label):
            mdv = rebuilt[label].Study.MetaDataVersion
            return next(i for i in mdv.ItemDef if i.OID == "IT.RESULT").DataType

        self.assertEqual(result_type("v1"), "text")
        self.assertEqual(result_type("v2"), "integer")

    def test_shared_item_def_survives_with_each_dataset_scope(self):
        v1, _ = self._versions()
        inventory = DefineFlattener.flatten_versions({"v1": v1})
        rebuilt = DefineBuilder(inventory["v1"]).build()
        mdv = rebuilt.Study.MetaDataVersion

        # The two datasets still share exactly one ItemDef definition.
        result_defs = [i for i in mdv.ItemDef if i.OID == "IT.RESULT"]
        self.assertEqual(len(result_defs), 1)

        refs = {
            igd.OID: [w.WhereClauseOID for w in igd.ItemRef[0].WhereClauseRef]
            for igd in mdv.ItemGroupDef
        }
        self.assertEqual(refs["IG.A"], ["WC.A"])
        self.assertEqual(refs["IG.B"], ["WC.B"])

    def test_changing_one_versions_condition_leaves_other_versions_alone(self):
        v1, v2 = self._versions()
        inventory = DefineFlattener.flatten_versions({"v1": v1, "v2": v2})
        rebuilt = DefineBuilder(inventory).build_versions()

        def condition(label, oid):
            mdv = rebuilt[label].Study.MetaDataVersion
            wc = next(w for w in mdv.WhereClauseDef if w.OID == oid)
            return wc.RangeCheck[0].CheckValue[0]._content

        # Only WC.A differs between versions; WC.B is identical.
        self.assertEqual(condition("v1", "WC.A"), "A")
        self.assertEqual(condition("v2", "WC.A"), "A2")
        self.assertEqual(condition("v1", "WC.B"), "B")
        self.assertEqual(condition("v2", "WC.B"), "B")

    def test_no_cross_version_leakage_in_flattened_tables(self):
        v1, v2 = self._versions()
        inventory = DefineFlattener.flatten_versions({"v1": v1, "v2": v2})
        self.assertEqual(set(inventory), {"v1", "v2"})
        # v1's inventory still describes RESULT as text.
        names = inventory["v1"]["variables"].column_names
        types = {row[names.index("DataType")]
                 for row in inventory["v1"]["variables"].rows}
        self.assertEqual(types, {"text"})


class TestMissingWhereClauseTarget(TestCase):
    """A dangling WhereClauseRef is reported where it is referenced."""

    def _inventory_with_dangling_a_ref(self):
        item = DEF.ItemDef(OID="IT.RESULT", Name="RESULT", DataType="text",
                           Length=40)
        v2 = _define(
            "MDV.2",
            item_defs=[item],
            where_clauses=[_where_clause("WC.B", "IT.RESULT", "B")],
            item_groups=[
                _item_group("IG.A", [_item_ref("IT.RESULT", ["WC.MISSING"])]),
                _item_group("IG.B", [_item_ref("IT.RESULT", ["WC.B"])]),
            ],
        )
        inventory = DefineFlattener.flatten_versions({"v2": v2})
        # The source itself is allowed to carry a dangling ref; flattening
        # must not invent a definition for it.
        return inventory

    def test_issue_names_the_referencing_location_only(self):
        inventory = self._inventory_with_dangling_a_ref()
        issues = inventory.issues_for("v2")
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertIsInstance(issue, WhereClauseReferenceIssue)
        self.assertEqual(issue.scope, "v2")
        self.assertEqual(issue.parent_type, "ItemGroupDef")
        self.assertEqual(issue.owner_oid, "IG.A")
        self.assertEqual(issue.item_oid, "IT.RESULT")
        self.assertEqual(issue.where_clause_oid, "WC.MISSING")

    def test_missing_target_is_not_filled_from_another_version(self):
        v1 = _define(
            "MDV.1",
            item_defs=[DEF.ItemDef(OID="IT.RESULT", Name="RESULT",
                                   DataType="text", Length=40)],
            where_clauses=[_where_clause("WC.MISSING", "IT.RESULT", "orig")],
            item_groups=[_item_group("IG.A", [_item_ref("IT.RESULT", ["WC.MISSING"])])],
        )
        v2 = self._inventory_with_dangling_a_ref()["v2"]
        v1_datasets = DefineFlattener.flatten_versions({"v1": v1})["v1"]
        rebuilt = DefineBuilder({"v1": v1_datasets, "v2": v2}).build_versions()

        v2_mdv = rebuilt["v2"].Study.MetaDataVersion
        # v2 still has no WC.MISSING definition even though v1 defines one.
        self.assertNotIn("WC.MISSING", [w.OID for w in v2_mdv.WhereClauseDef])
        # The reference is preserved on the ItemRef that carried it.
        refs = [w.WhereClauseOID
                for w in v2_mdv.ItemGroupDef[0].ItemRef[0].WhereClauseRef]
        self.assertEqual(refs, ["WC.MISSING"])
        self.assertEqual(len(rebuilt.issues["v2"]), 1)
        self.assertEqual(rebuilt.issues["v1"], [])

    def test_scan_helper_is_standalone(self):
        inventory = self._inventory_with_dangling_a_ref()
        issues = find_unresolved_where_clause_refs(inventory["v2"], scope="v2")
        self.assertEqual([i.where_clause_oid for i in issues], ["WC.MISSING"])


class TestMultipleWhereClauseRefs(TestCase):
    """One ItemRef can carry several WhereClauseRefs; order is preserved."""

    def test_value_level_keeps_all_refs_in_order(self):
        vld = DEF.ValueListDef(
            OID="VL.RESULT",
            ItemRef=[DEF.ItemRef(
                ItemOID="IT.RESULT", Mandatory="No", OrderNumber=1,
                WhereClauseRef=[
                    DEF.WhereClauseRef(WhereClauseOID="WC.1"),
                    DEF.WhereClauseRef(WhereClauseOID="WC.2"),
                ])],
        )
        v1 = _define(
            "MDV.1",
            item_defs=[DEF.ItemDef(OID="IT.RESULT", Name="RESULT",
                                   DataType="text", Length=10)],
            where_clauses=[
                _where_clause("WC.1", "IT.RESULT", "x"),
                _where_clause("WC.2", "IT.RESULT", "y"),
            ],
            item_groups=[_item_group("IG.A", [_item_ref("IT.RESULT")])],
            value_list_defs=[vld],
        )
        inventory = DefineFlattener.flatten_versions({"v1": v1})
        table = inventory["v1"][ITEM_REF_WHERE_CLAUSE_TABLE]
        rows = [dict(zip(table.column_names, r)) for r in table.rows]
        value_refs = [(r["WhereClauseOID"], r["WhereClauseRefOrder"])
                      for r in rows if r["ParentType"] == "ValueListDef"]
        self.assertEqual(value_refs, [("WC.1", 1), ("WC.2", 2)])

        rebuilt = DefineBuilder(inventory["v1"]).build()
        item_ref = rebuilt.Study.MetaDataVersion.ValueListDef[0].ItemRef[0]
        self.assertEqual([w.WhereClauseOID for w in item_ref.WhereClauseRef],
                         ["WC.1", "WC.2"])


class TestVersionedFileRoundTrip(TestCase):
    """write_versions -> read_versions keeps versions separate."""

    def _two_versions(self):
        v1 = _define(
            "MDV.v1",
            item_defs=[DEF.ItemDef(OID="IT.RESULT", Name="RESULT",
                                   DataType="text", Length=40)],
            where_clauses=[_where_clause("WC.R", "IT.RESULT", "one")],
            item_groups=[_item_group("IG.A", [_item_ref("IT.RESULT", ["WC.R"])])],
        )
        v2 = _define(
            "MDV.v2",
            item_defs=[DEF.ItemDef(OID="IT.RESULT", Name="RESULT",
                                   DataType="integer", Length=8)],
            where_clauses=[_where_clause("WC.R", "IT.RESULT", "two")],
            item_groups=[_item_group("IG.A", [_item_ref("IT.RESULT", ["WC.R"])])],
        )
        return {"v1": v1, "v2": v2}

    def test_write_read_build(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            DefineFlattener.write_versions(self._two_versions(), tmpdir)
            loaded = DefineBuilder.read_versions(tmpdir)
            self.assertEqual(list(loaded), ["v1", "v2"])
            rebuilt = DefineBuilder(loaded).build_versions()
            self.assertEqual(
                rebuilt["v1"].Study.MetaDataVersion.ItemDef[0].DataType, "text")
            self.assertEqual(
                rebuilt["v2"].Study.MetaDataVersion.ItemDef[0].DataType,
                "integer")

    def test_labels_with_path_characters_round_trip(self):
        versions = self._two_versions()
        awkward = "https://example.org/MDV/v1"
        versions = {awkward: versions["v1"], "v2": versions["v2"]}
        with tempfile.TemporaryDirectory() as tmpdir:
            DefineFlattener.write_versions(versions, tmpdir)
            loaded = DefineBuilder.read_versions(tmpdir)
            self.assertEqual(list(loaded), [awkward, "v2"])


class TestSingleVersionApiUnchanged(TestCase):
    """The pre-existing single-version paths keep working as before."""

    def _one_version(self):
        return _define(
            "MDV.1",
            item_defs=[DEF.ItemDef(OID="IT.RESULT", Name="RESULT",
                                   DataType="text", Length=10)],
            where_clauses=[_where_clause("WC.R", "IT.RESULT", "x")],
            item_groups=[_item_group("IG.A", [_item_ref("IT.RESULT", ["WC.R"])])],
        )

    def test_flatten_all_and_build_round_trip(self):
        odm = self._one_version()
        flat = DefineFlattener(odm).flatten_all()
        rebuilt = DefineBuilder(flat).build()
        igd = rebuilt.Study.MetaDataVersion.ItemGroupDef[0]
        self.assertEqual([w.WhereClauseOID for w in igd.ItemRef[0].WhereClauseRef],
                         ["WC.R"])

    def test_legacy_value_level_single_column_still_rebuilds(self):
        # Inventories produced before the extension table must still rebuild:
        # build them by hand without item_ref_where_clauses.
        odm = self._one_version()
        flat = DefineFlattener(odm).flatten_all()
        flat.pop(ITEM_REF_WHERE_CLAUSE_TABLE)
        rebuilt = DefineBuilder(flat).build()
        self.assertEqual(
            rebuilt.Study.MetaDataVersion.ItemGroupDef[0].ItemRef[0].ItemOID,
            "IT.RESULT")

    def test_write_all_read_all_unchanged(self):
        odm = self._one_version()
        with tempfile.TemporaryDirectory() as tmpdir:
            DefineFlattener(odm).write_all(tmpdir)
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "study.json")))
            datasets = DefineBuilder.read_all(tmpdir)
            rebuilt = DefineBuilder(datasets).build()
            self.assertEqual(
                rebuilt.Study.MetaDataVersion.ItemGroupDef[0].OID, "IG.A")


class TestInventoryValidation(TestCase):
    """Bad multi-version input fails loudly rather than merging silently."""

    def test_duplicate_labels_rejected(self):
        odm = _define("MDV.1",
                      item_defs=[DEF.ItemDef(OID="IT.R", Name="R",
                                             DataType="text")],
                      where_clauses=[], item_groups=[])
        with self.assertRaises(ValueError):
            DefineFlattener.flatten_versions([("dup", odm), ("dup", odm)])

    def test_derived_duplicate_labels_rejected(self):
        odm = _define("SAME.MDV",
                      item_defs=[DEF.ItemDef(OID="IT.R", Name="R",
                                             DataType="text")],
                      where_clauses=[], item_groups=[])
        with self.assertRaises(ValueError):
            DefineFlattener.flatten_versions([odm, odm])

    def test_derived_label_uses_metadata_version_oid(self):
        odm = _define("MDV.XYZ",
                      item_defs=[DEF.ItemDef(OID="IT.R", Name="R",
                                             DataType="text")],
                      where_clauses=[], item_groups=[])
        inventory = DefineFlattener.flatten_versions([odm])
        self.assertEqual(inventory.orders, ["MDV.XYZ"])
