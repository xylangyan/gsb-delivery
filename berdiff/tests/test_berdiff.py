import json
import os
import tempfile
import unittest
from fractions import Fraction

from berdiff.ber import (
    decode_integer,
    decode_real,
    parse_tlv,
    parse_tlv_tree,
    tlv_path,
    ExactReal,
    BERError,
)
from berdiff.scopes import coalesce_intervals, Interval, parse_interval
from berdiff.sliceio import FileSource, SliceAccounting
from berdiff.slicewalk import extract_intervals, resolve_path_sliced
from berdiff.demo import build_demo_package, integer_tlv, real_decimal, real_binary_half, tlv, T_SEQ, T_INT
from berdiff.manifest import discover_package, resolve_path
from berdiff.cli import execute_revision
from berdiff.report import verify_report


class CodecTests(unittest.TestCase):
    def test_integer_two_complement_exact(self):
        self.assertEqual(decode_integer(bytes([0x2A])), 42)
        self.assertEqual(decode_integer(bytes([0xFF])), -1)
        self.assertEqual(decode_integer(bytes([0x80])), -128)
        self.assertEqual(decode_integer(bytes([0x00, 0x80])), 128)

    def test_real_decimal_exact(self):
        value = decode_real(bytes([0x02]) + b"1.5")
        self.assertIsInstance(value, ExactReal)
        self.assertEqual(value.value, Fraction(3, 2))
        self.assertEqual(value.naive_float_text(), "1.5")

    def test_real_binary_dual_encoding_same_exact_value(self):
        decimal = decode_real(bytes([0x02]) + b"1.5")
        binary = decode_real(real_binary_half()[2:])  # strip TLV tag+length
        self.assertEqual(decimal.value, binary.value, Fraction(3, 2))
        self.assertEqual(binary.encoding_family, "binary")

    def test_float_collision_pair_is_distinct_exact(self):
        low = decode_real(bytes([0x02]) + b"0.1")
        high_text = "0.1000000000000000055511151231257827021181583404541015625"
        high = decode_real(bytes([0x02]) + high_text.encode())
        self.assertNotEqual(low.value, high.value)
        self.assertEqual(repr(float(low.value)), repr(float(high.value)), "0.1")
        self.assertEqual(low.naive_float_text(), high.naive_float_text())

    def test_real_special_values(self):
        self.assertEqual(decode_real(b"\x40").kind, "positive_infinity")
        self.assertEqual(decode_real(b"\x41").kind, "negative_infinity")
        self.assertEqual(decode_real(b"\x42").kind, "nan")
        self.assertEqual(decode_real(b"\x43").kind, "negative_zero")

    def test_real_special_indicator_with_extra_octets(self):
        # Compliance vector tc8: indicator 0x41 followed by non-content octets.
        self.assertEqual(decode_real(b"\x41\x00\x00").kind, "negative_infinity")

    def test_real_astronomical_exponent_rejected_fast(self):
        # Compliance vector tc15 shape: 9-octet exponent ~2^63 would make
        # exact Fraction expansion hang; the decoder must reject by budget.
        content = bytes([0x83, 0x09]) + bytes(
            [0x7F, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFB]
        ) + b"\x05"
        with self.assertRaises(BERError):
            decode_real(content)

    def test_interval_coalesce_abutting_and_overlap(self):
        merged = coalesce_intervals([Interval(10, 20), Interval(20, 30), Interval(25, 40)])
        self.assertEqual(merged, [Interval(10, 40)])
        self.assertEqual(parse_interval([3, 7]), Interval(3, 7))


class TlvOffsetTests(unittest.TestCase):
    def test_ranges_are_absolute_and_half_open(self):
        inner = integer_tlv(42)  # 02 01 2a -> 3 bytes
        outer = tlv(T_SEQ, inner)  # 30 03 <inner> -> tag+len header 2 bytes
        node = parse_tlv(outer, 0, base=100)
        self.assertEqual(node.start, 100)
        self.assertEqual(node.value_start, 102)
        self.assertEqual(node.end, 105)
        child = node.children[0]
        self.assertEqual(child.unit_range, (102, 105))
        self.assertEqual(decode_integer(child.content), 42)
        self.assertTrue(tlv_path(child).endswith("U:2:INTEGER#0"))

    def test_long_length_primitive(self):
        content = b"x" * 300
        blob = tlv(0x04, content)  # primitive OCTET STRING, long form length
        self.assertEqual(blob[0], 0x04)
        self.assertEqual(blob[1], 0x82)
        node = parse_tlv(blob)
        self.assertEqual(node.length, 300)
        self.assertEqual(node.value_start, 4)
        self.assertEqual(node.end, 304)
        self.assertEqual(node.content, content)


class DemoScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.package = os.path.join(cls.tmp.name, "pkg")
        cls.info = build_demo_package(cls.package)
        cls.layout = discover_package(cls.package)
        cls.out_v1 = os.path.join(cls.tmp.name, "out-v1")
        cls.out_v2 = os.path.join(cls.tmp.name, "out-v2")
        cls.r1 = execute_revision(cls.layout, "v1", False, cls.out_v1, force=True)
        cls.r2 = execute_revision(cls.layout, "v2", True, cls.out_v2, force=True)
        with open(cls.r2["json"], encoding="utf-8") as handle:
            cls.report_v2 = json.load(handle)
        with open(cls.r1["json"], encoding="utf-8") as handle:
            cls.report_v1 = json.load(handle)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_four_required_classes_present(self):
        stats = self.report_v2["stats"]
        self.assertGreaterEqual(stats["business_value_equal"], 2)
        self.assertGreaterEqual(stats["encoding_changed"], 2)
        self.assertEqual(stats["value_changed"], 2)
        self.assertEqual(stats["unknown_extension_unverified"], 6)

    def test_dual_real_encoding_classified_encoding_change_with_equal_exact(self):
        coeff = [r for r in self.report_v2["records"] if r["label"] == "系数（REAL 两种合法编码同值）"][0]
        self.assertEqual(coeff["classification"], "encoding_changed")
        self.assertTrue(coeff["exact_value_equal"])
        self.assertEqual(coeff["value_left"]["exact"], "3/2")
        self.assertEqual(coeff["value_right"]["exact"], "3/2")
        self.assertNotEqual(coeff["left"]["unit_sha256"], coeff["right"]["unit_sha256"])

    def test_float_collision_is_value_change(self):
        drift = [r for r in self.report_v2["records"] if r["label"].startswith("漂移")][0]
        self.assertEqual(drift["classification"], "value_changed")
        self.assertFalse(drift["exact_value_equal"])
        self.assertTrue(drift["naive_float_collision"])
        self.assertEqual(drift["value_left"]["naive_float_text"], "0.1")
        self.assertEqual(drift["value_right"]["naive_float_text"], "0.1")

    def test_integer_value_change_and_equal(self):
        pressure = [r for r in self.report_v2["records"] if r["label"].startswith("压力")][0]
        self.assertEqual(pressure["classification"], "value_changed")
        self.assertEqual(pressure["value_left"]["exact"], "100")
        self.assertEqual(pressure["value_right"]["exact"], "101")
        count = [r for r in self.report_v2["records"] if r["label"].startswith("同标签")][0]
        self.assertEqual(count["classification"], "business_value_equal")

    def test_unknown_extensions_quarantined_with_container_ranges(self):
        unknown = [r for r in self.report_v2["records"] if r["classification"] == "unknown_extension_unverified"]
        self.assertEqual(len(unknown), 6)
        for record in unknown:
            ref = record["left"] or record["right"]
            self.assertIsNotNone(ref["container_range"])
            self.assertEqual(record["evidence_status"], "insufficient_semantic_evidence")
            self.assertIn("不宣称语义等价", " ".join(record["notes"]))
        forms = [f for r in unknown for f in r["observed_numeric_forms"]]
        self.assertIn("42", [f["exact"] for f in forms if f["kind"] == "INTEGER"])
        self.assertIn("3/2", [f["exact"] for f in forms if f["kind"] == "REAL"])

    def test_multi_query_same_slice_admitted_once(self):
        drift = [r for r in self.report_v2["records"] if r["label"].startswith("漂移")][0]
        self.assertIn("Q-DRIFT-A", drift["approved_by"])
        self.assertIn("Q-DRIFT-B", drift["approved_by"])
        events = self.report_v2["scope_dedup_events"]
        drift_events = [e for e in events if e["record_id"] == drift["record_id"]]
        self.assertEqual(len(drift_events), 1)
        self.assertEqual(drift_events[0]["admitted_change_count"], 1)
        self.assertIn(drift["record_id"], self.report_v2["admitted_changes"])
        self.assertEqual(self.report_v2["stats"]["admitted_changes_after_dedup"], 4)

    def test_late_signature_only_extends_its_approved_scope(self):
        segmented = [r for r in self.report_v2["records"] if r["label"].startswith("分段")][0]
        segmented_v1 = [r for r in self.report_v1["records"] if r["label"].startswith("分段")][0]
        self.assertFalse(segmented_v1["in_scope"])
        self.assertIn(segmented_v1["record_id"], self.report_v1["changes_not_admitted"])
        self.assertTrue(segmented["in_scope"])
        self.assertIn("CS-LATE-1", segmented["approved_by"])
        self.assertEqual(self.report_v1["stats"]["admitted_changes_after_dedup"], 3)
        # v1 artifacts remain in place after v2 generation
        self.assertTrue(os.path.exists(self.r1["json"]))
        self.assertTrue(os.path.exists(self.r1["markdown"]))

    def test_legacy_audit_distinguishes_extension_paths(self):
        audit = self.report_v2["legacy_audit"]
        by_path = {item["legacy_path"]: item for item in audit}
        ext_item = by_path[
            "/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0/U:2:INTEGER#0"
        ]
        self.assertTrue(ext_item["inside_unknown_extension"])
        self.assertEqual(ext_item["corrected_classification"], "unknown_extension_unverified")
        known_item = by_path["/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#0"]
        self.assertFalse(known_item["inside_unknown_extension"])
        self.assertIsNone(known_item["corrected_classification"])

    def test_report_verification_recomputes_hashes(self):
        result = verify_report(self.report_v2, package_root=self.package)
        self.assertTrue(result["overall_ok"])
        self.assertEqual(result["checked_refs"], 18)
        self.assertEqual(result["mismatches"], [])

    def test_bounded_archive_slice_reads_only_approved_bytes(self):
        audit = self.info["slice_audit"]
        accounting = SliceAccounting()
        source = FileSource(self.info["paths"]["archive"], accounting)
        try:
            nodes = extract_intervals(source, [tuple(audit["approved_slice"])], accounting)
        finally:
            source.close()
        self.assertEqual(len(nodes), 1)
        metric_path = "/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#1"
        sliced = resolve_path_sliced(
            FileSource(self.info["paths"]["archive"], SliceAccounting()), metric_path
        )
        self.assertEqual(decode_integer(sliced[0].content), 777)
        self.assertLess(accounting.bytes_read, audit["archive_size"] // 100)
        self.assertLess(accounting.peak_buffer_bytes, 64)

    def test_markdown_contains_required_sections_and_locators(self):
        with open(self.r2["markdown"], encoding="utf-8") as handle:
            md = handle.read()
        for title in ("真实业务值相等", "编码改变", "值变更", "未知扩展", "重开核验", "旧对照出件审计"):
            self.assertIn(title, md)
        self.assertIn("working-v1", md)
        self.assertIn("完整单元字节区间", md)
        self.assertIn("附着容器区间", md)
        self.assertIn("Q-DRIFT-A", md)
        self.assertIn("CS-LATE-1", md)


class RepoVectorsSmokeTests(unittest.TestCase):
    def test_shipped_ber_vectors_parse_or_are_rejected_as_ber(self):
        here = os.path.dirname(os.path.abspath(__file__))
        repo_root = os.path.abspath(os.path.join(here, "..", ".."))
        suite_dir = os.path.join(repo_root, "tests", "testsuite")
        if not os.path.isdir(suite_dir):
            self.skipTest("python-asn1 testsuite not present")
        ber_files = sorted(
            os.path.join(suite_dir, name)
            for name in os.listdir(suite_dir)
            if name.endswith(".ber")
        )
        self.assertEqual(len(ber_files), 48)
        parsed = 0
        rejected = 0
        for path in ber_files:
            with open(path, "rb") as handle:
                data = handle.read()
            try:
                roots = parse_tlv_tree(data)
                self.assertTrue(roots, path)
                parsed += 1
            except BERError:
                # The Free ASN.1 compliance suite intentionally includes
                # truncated / impossible length / tag encodings; a strict
                # parser must reject them with BERError rather than crash.
                rejected += 1
        self.assertGreaterEqual(parsed, 30)
        self.assertEqual(parsed + rejected, 48)


if __name__ == "__main__":
    unittest.main(verbosity=2)
