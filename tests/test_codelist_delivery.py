import csv
import json
import tempfile
import unittest
from pathlib import Path

from odmlib import codelist_delivery as cd


CONTROL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     xmlns:def="http://www.cdisc.org/ns/def/v2.1"
     xmlns:xlink="http://www.w3.org/1999/xlink"
     FileOID="FILE.CTRL" FileType="Snapshot"
     CreationDateTime="2026-12-01T00:00:00"
     ODMVersion="1.3.2" def:Context="Submission">
  <Study OID="ST.CTRL">
    <GlobalVariables>
      <StudyName>Control</StudyName>
      <StudyDescription>Control study</StudyDescription>
      <ProtocolName>CTRL</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.CTRL" Name="Control MDV"
                     def:DefineVersion="2.1.0">
      <ItemDef OID="IT.SEASON" Name="SEASON" DataType="text" Length="10">
        <CodeListRef CodeListOID="CL.SEASON"/>
      </ItemDef>
      <ItemDef OID="IT.COUNTRY" Name="COUNTRY" DataType="text" Length="10">
        <CodeListRef CodeListOID="CL.COUNTRY"/>
      </ItemDef>
      <ItemDef OID="IT.UNIT" Name="UNIT" DataType="text" Length="10">
        <CodeListRef CodeListOID="CL.UNIT"/>
      </ItemDef>
      <CodeList OID="CL.SEASON" Name="Season" DataType="text">
        <CodeListItem CodedValue="ETE">
          <Decode>
            <TranslatedText xml:lang="fr">été</TranslatedText>
            <TranslatedText xml:lang="en">summer</TranslatedText>
          </Decode>
        </CodeListItem>
        <CodeListItem CodedValue="SUMMER">
          <Decode>
            <TranslatedText xml:lang="fr-CA">été</TranslatedText>
          </Decode>
        </CodeListItem>
        <CodeListItem CodedValue="HIVER">
          <Decode>
            <TranslatedText xml:lang="fr-CA"></TranslatedText>
            <TranslatedText xml:lang="en">winter</TranslatedText>
          </Decode>
        </CodeListItem>
      </CodeList>
      <CodeList OID="CL.SEASON.LEGACY" Name="Season" DataType="text">
        <CodeListItem CodedValue="ETE">
          <Decode>
            <TranslatedText xml:lang="fr-CA">ROGUE</TranslatedText>
          </Decode>
        </CodeListItem>
        <CodeListItem CodedValue="HIVER">
          <Decode>
            <TranslatedText xml:lang="fr-CA">rogue-hiver</TranslatedText>
          </Decode>
        </CodeListItem>
      </CodeList>
      <CodeList OID="CL.COUNTRY" Name="Country" DataType="text">
        <ExternalCodeList Dictionary="ISO 3166"/>
      </CodeList>
      <CodeList OID="CL.UNIT" Name="Unit" DataType="text">
        <ExternalCodeList Dictionary="UCUM" Version="2.1"/>
      </CodeList>
    </MetaDataVersion>
  </Study>
</ODM>
"""

CONFLICT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     xmlns:def="http://www.cdisc.org/ns/def/v2.1"
     FileOID="FILE.CONF" FileType="Snapshot"
     CreationDateTime="2026-12-01T00:00:00"
     ODMVersion="1.3.2" def:Context="Submission">
  <Study OID="ST.CONF">
    <GlobalVariables>
      <StudyName>Conflict</StudyName>
      <StudyDescription>Conflict study</StudyDescription>
      <ProtocolName>CONF</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.CONF" Name="Conflict MDV"
                     def:DefineVersion="2.1.0">
      <ItemDef OID="IT.CONF" Name="CONF" DataType="text" Length="10">
        <CodeListRef CodeListOID="CL.CONF"/>
      </ItemDef>
      <ItemDef OID="IT.ENUM" Name="ENUM" DataType="text" Length="10">
        <CodeListRef CodeListOID="CL.ENUM"/>
      </ItemDef>
      <CodeList OID="CL.CONF" Name="Conflicting" DataType="text">
        <CodeListItem CodedValue="X">
          <Decode>
            <TranslatedText xml:lang="fr">un</TranslatedText>
            <TranslatedText xml:lang="fr">une</TranslatedText>
          </Decode>
        </CodeListItem>
        <CodeListItem CodedValue="Y">
          <Decode>
            <TranslatedText xml:lang="fr">oui</TranslatedText>
          </Decode>
        </CodeListItem>
        <CodeListItem CodedValue="Y">
          <Decode>
            <TranslatedText xml:lang="fr">oui</TranslatedText>
          </Decode>
        </CodeListItem>
        <CodeListItem CodedValue="Z">
          <Decode>
            <TranslatedText xml:lang="fr">bon</TranslatedText>
            <TranslatedText xml:lang="en">good</TranslatedText>
            <TranslatedText xml:lang="en">well</TranslatedText>
          </Decode>
        </CodeListItem>
      </CodeList>
      <CodeList OID="CL.ENUM" Name="Enumerated" DataType="text">
        <EnumeratedItem CodedValue="A"/>
      </CodeList>
    </MetaDataVersion>
  </Study>
</ODM>
"""


class CodelistDeliveryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.define_path = self.tmp / "control_define.xml"
        self.define_path.write_text(CONTROL_XML, encoding="utf-8")
        self.results = cd.generate(self.define_path)

    def load_map(self, client, codelist="CL.SEASON"):
        return {row.coded_value: (row.display_text, row.display_lang)
                for row in self.results[client].load_rows
                if row.codelist_oid == codelist}

    def rejects(self, client, kind=None, codelist="CL.SEASON"):
        return [row for row in self.results[client].reject_rows
                if row.codelist_oid == codelist
                and (kind is None or row.kind == kind)]

    def test_fr_client_forward_load_keeps_both_codes(self):
        fr = self.load_map("fr")
        self.assertEqual(fr["ETE"], ("été", "fr"))
        self.assertEqual(fr["SUMMER"], ("été", "fr-CA"))
        self.assertNotIn("HIVER", fr)

    def test_fr_client_reverse_lookup_conflict_lists_all_codes(self):
        ambiguous = self.rejects("fr", cd.REJECT_REVERSE_AMBIGUOUS)
        self.assertEqual(len(ambiguous), 1)
        row = ambiguous[0]
        self.assertEqual(row.display_text, "été")
        self.assertIn("ETE", row.detail)
        self.assertIn("SUMMER", row.detail)

    def test_fr_client_explicit_empty_blocks_default_fallback(self):
        empty = self.rejects("fr", cd.REJECT_EMPTY_TEXT)
        self.assertEqual(len(empty), 1)
        self.assertEqual(empty[0].coded_value, "HIVER")
        self.assertIn("fr-CA", empty[0].detail)
        self.assertIn("no fallback", empty[0].detail)

    def test_en_client_uses_english_text(self):
        en = self.load_map("en")
        self.assertEqual(en["HIVER"], ("winter", "en"))
        self.assertEqual(en["ETE"], ("summer", "en"))
        no_text = self.rejects("en", cd.REJECT_NO_TEXT)
        self.assertEqual([row.coded_value for row in no_text], ["SUMMER"])

    def test_default_client_has_no_language_layer_only(self):
        self.assertEqual(self.load_map("default"), {})
        no_text = self.rejects("default", cd.REJECT_NO_TEXT)
        self.assertEqual({row.coded_value for row in no_text},
                         {"ETE", "SUMMER", "HIVER"})

    def test_unreferenced_codelist_has_no_effect(self):
        for client in cd.DEFAULT_CLIENTS:
            tables = self.results[client.name]
            texts = [row.display_text for row in tables.load_rows]
            details = [row.detail for row in tables.reject_rows]
            self.assertNotIn("ROGUE", texts)
            self.assertFalse(any("ROGUE" in d for d in details))
            self.assertFalse(any("rogue-hiver" in d for d in details))
            self.assertNotIn("CL.SEASON.LEGACY",
                             {row.codelist_oid
                              for row in tables.load_rows + tables.reject_rows})
        fr = self.load_map("fr")
        self.assertEqual(fr["ETE"], ("été", "fr"))
        ambiguous = self.rejects("fr", cd.REJECT_REVERSE_AMBIGUOUS)
        self.assertEqual(len(ambiguous), 1)
        manifest = self.results["fr"].manifest
        ignored = {entry["oid"] for entry in manifest["ignored_codelists"]}
        self.assertIn("CL.SEASON.LEGACY", ignored)

    def test_manifest_carries_upstream_and_external_versions(self):
        manifest = self.results["fr"].manifest
        self.assertEqual(manifest["define_version"], "2.1.0")
        self.assertEqual(manifest["metadata_version_oid"], "MDV.CTRL")
        entries = {entry["oid"]: entry for entry in manifest["codelists"]}
        country = entries["CL.COUNTRY"]
        self.assertFalse(country["loadable"])
        self.assertIn("Version", country["not_loadable_reason"])
        unit = entries["CL.UNIT"]
        self.assertTrue(unit["loadable"])
        self.assertEqual(unit["external"]["version"], "2.1")
        self.assertEqual(unit["external"]["dictionary"], "UCUM")

    def test_generate_writes_tables_and_manifests(self):
        out_dir = self.tmp / "out"
        cd.generate(self.define_path, out_dir=out_dir)
        for client in cd.DEFAULT_CLIENTS:
            load_path = out_dir / f"{client.name}_load.csv"
            reject_path = out_dir / f"{client.name}_reject.csv"
            manifest_path = out_dir / f"{client.name}_manifest.json"
            for path in (load_path, reject_path, manifest_path):
                self.assertTrue(path.exists(), path)
            with open(load_path, newline="", encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[0], cd.LOAD_HEADER)
            with open(reject_path, newline="", encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[0], cd.REJECT_HEADER)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["client"], client.name)
            self.assertEqual(manifest["define_version"], "2.1.0")


class CodelistConflictTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        define_path = Path(self._tmp.name) / "conflict_define.xml"
        define_path.write_text(CONFLICT_XML, encoding="utf-8")
        self.results = cd.generate(define_path)

    def test_same_code_same_language_different_texts_is_conflict(self):
        fr_load = {row.coded_value for row in self.results["fr"].load_rows}
        self.assertNotIn("X", fr_load)
        conflicts = [row for row in self.results["fr"].reject_rows
                     if row.kind == cd.REJECT_CONFLICT]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].coded_value, "X")
        self.assertIn("'un'", conflicts[0].detail)
        self.assertIn("'une'", conflicts[0].detail)

    def test_identical_duplicates_are_not_conflicts(self):
        fr_load = {row.coded_value: row.display_text
                   for row in self.results["fr"].load_rows}
        self.assertEqual(fr_load["Y"], "oui")

    def test_conflict_outside_consulted_layers_is_not_visible(self):
        fr_load = {row.coded_value: row.display_text
                   for row in self.results["fr"].load_rows}
        self.assertEqual(fr_load["Z"], "bon")
        conflicts = [row for row in self.results["fr"].reject_rows
                     if row.kind == cd.REJECT_CONFLICT
                     and row.coded_value == "Z"]
        self.assertEqual(conflicts, [])

    def test_enumerated_item_displays_coded_value(self):
        default_load = {row.coded_value: (row.display_text, row.display_lang)
                        for row in self.results["default"].load_rows
                        if row.codelist_oid == "CL.ENUM"}
        self.assertEqual(default_load["A"], ("A", ""))


if __name__ == "__main__":
    unittest.main()
