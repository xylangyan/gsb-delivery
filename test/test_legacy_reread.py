# -*- coding: utf-8 -*-

# This file is part of pymarc. It is subject to the license terms in the
# LICENSE file found in the top-level directory of this distribution and at
# https://opensource.org/licenses/BSD-2-Clause. pymarc may be copied, modified,
# propagated, or distributed according to the terms contained in the LICENSE
# file.

"""旧 MARC 回读场景测试：真实 MARCReader strict/force_utf8 行为与校勘规则。"""

import unittest
import unicodedata

from legacy_reread.builder import (
    build_supply_volumes,
    directory_index,
    EXPLICIT_CP1251_RECORD,
)
from legacy_reread.collation import build_signed_groups
from legacy_reread.planning import compare_plans, evaluate_handoff
from legacy_reread.reread import (
    APPROVED_POLICIES,
    index_results,
    reread,
    strict_reader_raises,
)

MARC8 = APPROVED_POLICIES["marc8_leader"]
UTF8 = APPROVED_POLICIES["utf8_forced"]
CP1251 = APPROVED_POLICIES["explicit_cp1251"]


class BuilderTest(unittest.TestCase):
    def setUp(self):
        self.volumes = build_supply_volumes()

    def test_leader_is_24_bytes_and_flags_unset(self):
        for volume in self.volumes.values():
            raw = volume["raw"]
            self.assertEqual(len(raw), int(raw[0:5]))
            self.assertEqual(len(raw[0:24]), 24)
            self.assertEqual(raw[9:10], b" ")  # leader[9] 未标 a

    def test_raw_bytes_preserve_marc8_e2_and_utf8_c3a9(self):
        jia = self.volumes["JIA"]["raw"]
        yi = self.volumes["YI"]["raw"]
        self.assertIn(b"\xe2\x65", jia)  # MARC-8 组合重音 + e
        self.assertNotIn(b"\xc3\xa9", jia)
        self.assertIn(b"\xc3\xa9", yi)  # 真 UTF-8 预组构 é
        self.assertNotIn(b"\xe2\x65", yi)

    def test_directory_index_lengths_match_offsets(self):
        for volume in self.volumes.values():
            entries = directory_index(volume["raw"])
            self.assertTrue(all(tag.isdigit() for tag in entries))
            for length, offset in entries.values():
                self.assertGreater(length, 0)
                self.assertGreaterEqual(offset, 0)
            # 丙卷两条 245 在 dict 里按 tag 去重，唯一名为 001/100/245
            if volume["volume_id"] == "BING":
                self.assertEqual(len(entries), 3)


class ApprovedRereadTest(unittest.TestCase):
    def setUp(self):
        self.volumes = build_supply_volumes()
        self.results = {
            vid: reread(volume, APPROVED_POLICIES[volume["approved_policy"]])
            for vid, volume in self.volumes.items()
        }

    def test_jia_marc8_native_read_to_nfc_e_acute(self):
        result = self.results["JIA"]
        self.assertEqual(result.status, "ok")
        title = result.field_refs[("JIA", "245", 0, "a")]
        author = result.field_refs[("JIA", "100", 0, "a")]
        self.assertEqual(title.display, "Résumé /")
        self.assertEqual(author.display, "Duponté, Jean.")
        # 实际字形是预组构 é，原字节仍是 MARC-8 的 e2 65
        self.assertIn(b"\xe2\x65", title.raw_bytes)
        self.assertNotIn("́", title.display)

    def test_yi_forced_utf8_read_and_nfd_variant(self):
        result = self.results["YI"]
        self.assertEqual(result.status, "ok")
        title = result.field_refs[("YI", "245", 0, "a")]
        variant = result.field_refs[("YI", "246", 0, "a")]
        self.assertEqual(title.display, "Résumé /")
        self.assertIn(b"\xc3\xa9", title.raw_bytes)
        # force_utf8 不做 NFC：246 保留 e + 组合重音
        self.assertTrue(variant.nfc_changed)
        self.assertEqual(
            unicodedata.normalize("NFC", variant.display), "Résumé"
        )

    def test_directory_length_recorded_separately(self):
        for result in self.results.values():
            self.assertGreater(result.directory_entry_count, 0)
            self.assertEqual(
                result.directory_byte_len, result.directory_entry_count * 12
            )

    def test_each_volume_uses_one_consistent_policy(self):
        for volume_id, volume in self.volumes.items():
            result = self.results[volume_id]
            self.assertEqual(result.policy, volume["approved_policy"])
            policies = {
                ref.source_policy
                for ref in result.field_refs.values()
            }
            self.assertEqual(policies, {volume["approved_policy"]})


class ConflictingPolicyTest(unittest.TestCase):
    def setUp(self):
        self.volumes = build_supply_volumes()

    def test_jia_forced_utf8_is_strict_error(self):
        result = reread(self.volumes["JIA"], UTF8)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.exception_type, "UnicodeDecodeError")
        self.assertTrue(result.error_chunk_hex)
        # 非 permissive 的真实 strict 读法同样抛 UnicodeDecodeError
        exc_type, _ = strict_reader_raises(self.volumes["JIA"]["raw"], UTF8)
        self.assertIs(exc_type, UnicodeDecodeError)

    def test_yi_marc8_silently_misreads_glyphs(self):
        result = reread(self.volumes["YI"], MARC8)
        self.assertEqual(result.status, "ok")  # 不抛异常
        title = result.field_refs[("YI", "245", 0, "a")].display
        self.assertIn("©", title)  # ©
        self.assertIn("♭", title)  # ♭
        self.assertNotIn("é", title)

    def test_empty_and_error_results_are_distinct(self):
        empty = reread(b"", MARC8)
        self.assertEqual(empty.status, "empty")
        self.assertEqual(empty.source_byte_len, 0)
        self.assertEqual(empty.directory_entry_count, 0)
        error = reread(self.volumes["JIA"], UTF8)
        self.assertEqual(error.status, "error")
        self.assertNotEqual(empty.status, error.status)

    def test_explicit_known_encoding_reads_as_before(self):
        result = reread(EXPLICIT_CP1251_RECORD, CP1251)
        self.assertEqual(result.status, "ok")
        self.assertTrue(
            result.field_refs[("CP1251", "245", 0, "a")].display.startswith(
                EXPLICIT_CP1251_RECORD["expected_title"]
            )
        )


class CollationGroupTest(unittest.TestCase):
    def setUp(self):
        volumes = build_supply_volumes()
        results = {
            vid: reread(volume, APPROVED_POLICIES[volume["approved_policy"]])
            for vid, volume in volumes.items()
        }
        self.groups = build_signed_groups(index_results(results))

    def test_signed_order_and_nfc_composite_equality(self):
        g1 = self.groups["G1"]
        sequence = g1.signed_sequence()
        self.assertEqual([item["volume"] for item in sequence], ["JIA", "YI"])
        self.assertEqual(
            sequence[0]["nfc_composite"], sequence[1]["nfc_composite"]
        )
        self.assertNotEqual(
            sequence[0]["title_identity"], sequence[1]["title_identity"]
        )

    def test_equal_display_does_not_merge_cataloging_identity(self):
        collisions = self.groups["G1"].display_collision_check()
        self.assertIn("Résumé /", collisions)
        self.assertEqual(
            collisions["Résumé /"],
            [("JIA", "245", 0, "a"), ("YI", "245", 0, "a")],
        )

    def test_duplicate_ascii_fields_keep_separate_identities(self):
        g2 = self.groups["G2"]
        identities = {
            member.title_ref.identity for member in g2.members
        }
        self.assertIn(("BING", "245", 0, "a"), identities)
        self.assertIn(("BING", "245", 1, "a"), identities)
        self.assertEqual(len(identities), 2)


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.volumes = build_supply_volumes()
        self.approved = {
            vid: reread(volume, APPROVED_POLICIES[volume["approved_policy"]])
            for vid, volume in self.volumes.items()
        }
        groups = build_signed_groups(index_results(self.approved))
        handoff_volumes = {vid: self.volumes[vid] for vid in ("JIA", "YI")}
        handoff_approved = {vid: self.approved[vid] for vid in ("JIA", "YI")}
        forced_utf8 = {
            vid: reread(self.volumes[vid], UTF8) for vid in ("JIA", "YI")
        }
        forced_marc8 = {
            vid: reread(self.volumes[vid], MARC8) for vid in ("JIA", "YI")
        }
        self.verdict_utf8 = evaluate_handoff(
            "H1", "utf8_forced", handoff_volumes, forced_utf8,
            handoff_approved, groups,
        )
        self.verdict_marc8 = evaluate_handoff(
            "H2", "marc8_leader", handoff_volumes, forced_marc8,
            handoff_approved, groups,
        )

    def test_both_single_policy_handoffs_are_rejected(self):
        self.assertFalse(self.verdict_utf8.ok)
        self.assertFalse(self.verdict_marc8.ok)

    def test_conflict_reasons_cover_error_and_silent_misread(self):
        reason_utf8 = " ".join(self.verdict_utf8.reasons)
        reason_marc8 = " ".join(self.verdict_marc8.reasons)
        self.assertIn("UnicodeDecodeError", reason_utf8)
        self.assertIn("字形误读", reason_marc8)

    def test_whole_g1_evidence_rejected_but_g2_untouched(self):
        for verdict in (self.verdict_utf8, self.verdict_marc8):
            groups = {item["group"] for item in verdict.rejected_evidence}
            self.assertEqual(groups, {"G1"})
            identities = {item["identity"] for item in verdict.rejected_evidence}
            self.assertEqual(len(identities), 4)  # 甲乙各 245$a + 100$a

    def test_only_ascii_fields_remain_verifiable(self):
        identities = {
            item["identity"] for item in self.verdict_utf8.ascii_verifiable
        }
        self.assertIn(("JIA", "245", 0, "c"), identities)
        self.assertIn(("YI", "001", 0, "data"), identities)
        self.assertNotIn(("JIA", "245", 0, "a"), identities)
        self.assertNotIn(("YI", "100", 0, "a"), identities)


class SplitPlanTest(unittest.TestCase):
    def setUp(self):
        volumes = build_supply_volumes()
        results = {
            vid: reread(volume, APPROVED_POLICIES[volume["approved_policy"]])
            for vid, volume in volumes.items()
        }
        field_index = index_results(results)
        self.groups = build_signed_groups(field_index)
        self.ranked = compare_plans(volumes, self.groups, field_index)

    def test_ranking_prefers_max_signed_then_min_archive_moves(self):
        self.assertEqual([item["plan_id"] for item in self.ranked], ["P1", "P2"])
        self.assertEqual(self.ranked[0]["archived_volume_moves"], 0)
        self.assertEqual(self.ranked[1]["archived_volume_moves"], 2)
        self.assertEqual(
            self.ranked[0]["signed_field_total"],
            self.ranked[1]["signed_field_total"],
        )

    def test_group_identities_traceable_on_each_covering_receipt(self):
        for item in self.ranked:
            for receipt in item["receipts"]:
                for group in self.groups.values():
                    covers = any(
                        member.volume_id in receipt.volumes
                        for member in group.members
                    )
                    if covers:
                        self.assertTrue(
                            group.referenced_identities()
                            <= receipt.traceable_identities()
                        )
                self.assertEqual(receipt.notes, [])

    def test_seven_signed_field_identities_total(self):
        self.assertEqual(self.ranked[0]["signed_field_total"], 7)


def suite():
    loader = unittest.TestLoader()
    return loader.loadTestsFromModule(__import__(__name__))


if __name__ == "__main__":
    unittest.main()
