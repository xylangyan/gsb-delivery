"""Acceptance tests for the archive handover catalog."""

from __future__ import annotations

import unittest

from mistune.handover import (
    AliasGrant,
    HandoverError,
    ItemLocator,
    NoCompliantManuscript,
    PermissionRevision,
    ReceiptArchive,
    SourceDocument,
    compare_structure,
    parse_receipt,
)

RECEIPT_A = """# 手册甲

1. 核对交接范围。
2. 签收附件。
3. 复核班表，见 [班表][ops]。
   - 上游交接 [排班][plan]
   - 下游回执
4. 归档。

[ops]: https://a.example/ops
[plan]: https://a.example/plan
"""

RECEIPT_B = """# 手册乙

1. 准备清单。
2. 校验印章。
3. 封存样本。
4. 交班记录

   second paragraph with [班表][bops]

   - nested item

[bops]: https://b.example/ops
"""


def _normalize(text: str) -> str:
    lines = text.splitlines(keepends=True)
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("#")):
        lines.pop(0)
    return "".join(lines)


def _items(text: str, manual: str = "M", edition: str = "v1"):
    return parse_receipt(SourceDocument(manual=manual, edition=edition, text=text))


class TestReceiptProvenance(unittest.TestCase):
    def test_receipt_keeps_original_number_position_and_nested_links(self):
        items = _items(RECEIPT_A, manual="手册甲", edition="第一版")
        third = items[2]
        self.assertEqual(third.number, 3)
        self.assertEqual(third.start_line, 5)
        self.assertEqual(third.end_line, 7)
        self.assertTrue(third.tight)
        self.assertEqual([link.display for link in third.links], ["班表", "排班"])
        self.assertEqual([link.original_label for link in third.links], ["ops", "plan"])
        self.assertEqual([link.line for link in third.links], [5, 6])
        self.assertEqual([link.target_url for link in third.links], ["https://a.example/ops", "https://a.example/plan"])

    def test_same_number_from_two_editions_are_separate_claims(self):
        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="手册甲", edition="第一版", text=RECEIPT_A))
        archive.receive(SourceDocument(manual="手册乙", edition="第一版", text=RECEIPT_B))
        catalog = archive.issue(["手册甲", "手册乙"])
        numbers = [(record.ref.manual, record.number) for record in catalog.items]
        self.assertEqual(numbers, [("手册甲", 1), ("手册甲", 2), ("手册甲", 3), ("手册甲", 4)] + [("手册乙", 1), ("手册乙", 2), ("手册乙", 3), ("手册乙", 4)])
        third_claims = [record for record in catalog.items if record.number == 3]
        self.assertEqual(len(third_claims), 2)
        self.assertEqual({record.ref.manual for record in third_claims}, {"手册甲", "手册乙"})
        self.assertNotEqual(third_claims[0].ref.offset, third_claims[1].ref.offset)

    def test_merged_manuscript_preserves_tight_and_loose_items(self):
        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="甲", edition="v1", text=RECEIPT_A))
        archive.receive(SourceDocument(manual="乙", edition="v1", text=RECEIPT_B))
        catalog = archive.issue(["甲", "乙"])
        self.assertEqual(catalog.items[2].selected_tight, True)
        self.assertEqual(catalog.items[-1].selected_tight, False)
        self.assertIn("3. 复核班表，见 [班表][ops]。\n   - 上游交接 [排班][plan]", catalog.manuscript)
        self.assertIn("4. 交班记录\n\n   second paragraph", catalog.manuscript)


class TestAliasResolution(unittest.TestCase):
    def _archive(self):
        item_a = """1. 甲一
2. 甲二
3. 甲三 [班表][ops]

[ops]: https://first.example/ops
"""
        item_b = """1. 乙一
2. 乙二
3. 乙三
4. 乙四 [班表][ops]

   second paragraph

[ops]: https://second.example/ops
"""
        item_c = """1. 丙一 [班表][plan]

[plan]: https://third.example/plan
"""
        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="A", edition="v1", text=item_a))
        archive.receive(SourceDocument(manual="B", edition="v1", text=item_b))
        archive.receive(SourceDocument(manual="C", edition="v1", text=item_c))
        return archive

    def test_each_item_is_issuable_alone(self):
        archive = self._archive()
        archive.receive_permissions(
            PermissionRevision(
                manual="A",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="A", edition="v1", number=3), ("ops", "plan")),),
            )
        )
        catalog = archive.issue(["A"])
        self.assertEqual(catalog.items[-1].links[0].link.target_url, "https://first.example/ops")
        self.assertEqual(catalog.items[-1].links[0].link.selected_label, "ops")

    def test_three_items_together_name_two_permitted_names_and_third_blocker(self):
        archive = self._archive()
        archive.receive_permissions(
            PermissionRevision(
                manual="A",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="A", edition="v1", number=3), ("OPS", "plan")),),
            )
        )
        archive.receive_permissions(
            PermissionRevision(
                manual="B",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="B", edition="v1", number=4), ("OPS",)),),
            )
        )
        archive.receive_permissions(
            PermissionRevision(
                manual="C",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="C", edition="v1", number=1), ("plan",), locked=True),),
            )
        )
        with self.assertRaises(NoCompliantManuscript) as raised:
            archive.issue(["A", "B", "C"])
        message = str(raised.exception)
        self.assertIn("OPS", message)
        self.assertIn("plan", message)
        self.assertIn("https://first.example/ops", message)
        self.assertIn("https://second.example/ops", message)
        self.assertIn("https://third.example/plan", message)
        self.assertGreaterEqual(len(raised.exception.conflicts), 2)

    def test_opening_third_plan_rereads_each_original_target(self):
        archive = self._archive()
        archive.receive_permissions(
            PermissionRevision(
                manual="A",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="A", edition="v1", number=3), ("ops", "plan")),),
            )
        )
        archive.receive_permissions(
            PermissionRevision(
                manual="B",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="B", edition="v1", number=4), ("OPS",)),),
            )
        )
        archive.receive_permissions(
            PermissionRevision(
                manual="C",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="C", edition="v1", number=1), ("plan", "plan-c")),),
            )
        )
        catalog = archive.issue(["A", "B", "C"])
        targets = [(record.ref.manual, record.links[0].link.target_url) for record in catalog.items if record.links]
        self.assertEqual(targets, [("A", "https://first.example/ops"), ("B", "https://second.example/ops"), ("C", "https://third.example/plan")])
        self.assertTrue(catalog.items[2].selected_tight)
        self.assertFalse(catalog.items[6].selected_tight)
        self.assertEqual(
            [record.number for record in catalog.items if record.ref.manual == "A"],
            [1, 2, 3],
        )
        self.assertEqual(
            [record.number for record in catalog.items if record.ref.manual == "B"],
            [1, 2, 3, 4],
        )


class TestManuscriptAcceptance(unittest.TestCase):
    def test_removing_blank_line_reports_tightness_damage(self):
        items = _items(RECEIPT_B)
        damaged = _normalize(RECEIPT_B).replace("3. 封存样本。\n", "3. 封存样本。")
        damage = compare_structure(items, damaged)
        self.assertTrue(damage)

    def test_extracting_second_paragraph_reports_paragraph_damage(self):
        items = _items(RECEIPT_B)
        damaged = _normalize(RECEIPT_B).replace("   second paragraph with [班表][bops]\n\n", "")
        damage = compare_structure(items, damaged)
        self.assertTrue(any(entry.path[-1] == "paragraphs" for entry in damage))
        self.assertTrue(any("paragraph" in entry.message for entry in damage))


class TestImmutableIssuedCatalog(unittest.TestCase):
    def test_later_permissions_do_not_rewrite_earlier_catalog(self):
        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="甲", edition="v1", text=RECEIPT_A))
        archive.receive_permissions(
            PermissionRevision(
                manual="甲",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="甲", edition="v1", number=3), ("ops", "plan")),),
            )
        )
        first = archive.issue(["甲"])
        self.assertEqual(first.manuscript, _normalize(RECEIPT_A))
        archive.receive_permissions(
            PermissionRevision(
                manual="甲",
                edition="v1",
                revision="r2",
                grants=(AliasGrant(ItemLocator(manual="甲", edition="v1", number=3), ("plan", "plan-new")),),
            )
        )
        second = archive.issue(["甲"])
        self.assertNotEqual(first.manuscript, second.manuscript)
        self.assertEqual(
            [snapshot.revision for snapshot in first.permissions],
            ["r1"],
        )
        self.assertEqual(
            [snapshot.revision for snapshot in second.permissions],
            ["r2"],
        )
        self.assertIn("[ops]: https://a.example/ops", first.manuscript)
        self.assertIn("[plan-new]: https://a.example/ops", second.manuscript)

    def test_receipt_conflict_is_refused(self):
        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="甲", edition="v1", text=RECEIPT_A))
        with self.assertRaises(HandoverError):
            archive.receive(SourceDocument(manual="甲", edition="v1", text=RECEIPT_B))


class TestMalformedClaims(unittest.TestCase):
    def test_inline_link_does_not_count_as_grantable_reference(self):
        items = _items("""1. a [班表](https://inline)

[ops]: https://defined
""")
        self.assertEqual(items[0].links, ())


if __name__ == "__main__":
    unittest.main()


class TestClaimIdentity(unittest.TestCase):
    def test_repeated_number_requires_real_occurrence(self):
        text = """# 甲
3. first
4. second

# 乙
3. third
4. fourth

[ops]: https://x
"""
        from mistune.handover import AliasGrant

        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="手册", edition="v1", text=text))
        archive.receive_permissions(
            PermissionRevision(
                manual="手册",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="手册", edition="v1", number=3), ("ops",)),),
            )
        )
        with self.assertRaises(NoCompliantManuscript):
            archive.issue(["手册"])

    def test_offset_claim_is_unambiguous(self):
        text = """# 甲
3. first [班表][ops]

# 乙
3. third

[ops]: https://x
"""
        items = _items(text, manual="手册")
        first = items[0]
        from mistune.handover import AliasGrant

        archive = ReceiptArchive()
        archive.receive(SourceDocument(manual="手册", edition="v1", text=text))
        archive.receive_permissions(
            PermissionRevision(
                manual="手册",
                edition="v1",
                revision="r1",
                grants=(AliasGrant(ItemLocator(manual="手册", edition="v1", offset=first.ref.offset), ("ops",)),),
            )
        )
        catalog = archive.issue(["手册"])
        self.assertEqual(catalog.items[0].links[0].link.target_url, "https://x")
        self.assertEqual(len(catalog.items[0].links), 1)
