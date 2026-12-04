"""跨卷校勘组。

一个校勘组围绕同一题名或人名建立，但组员的身份是**原字段**而不是显示
字符串：组内保存原 245/100 发生时的具体字段引用、可做的 NFC 规范化，
以及两个原组合结果的已签顺序。
"""

from dataclasses import dataclass, field

from legacy_reread.model import FieldRef, nfc


@dataclass
class GroupMember:
    """校勘组里的一个原字段组合（245 + 100 来自同一条原记录）。"""

    volume_id: str
    title_ref: FieldRef
    author_ref: FieldRef
    signed_order: int

    @property
    def composite_key(self):
        """原组合结果键：题名与人名的 NFC 规范化值。"""
        return (nfc(self.title_ref.display), nfc(self.author_ref.display))

    @property
    def raw_composite(self):
        """未规范化的原组合结果，保留真实字形。"""
        return (self.title_ref.display, self.author_ref.display)

@dataclass
class CollationGroup:
    """已签的跨卷校勘组。"""

    group_id: str
    name: str
    members: list = field(default_factory=list)

    def add(self, member):
        """加入一个原字段组合组员。"""
        self.members.append(member)

    def signed_sequence(self):
        """两个原组合结果的已签顺序。"""
        return [
            {
                "order": m.signed_order,
                "volume": m.volume_id,
                "raw_composite": m.raw_composite,
                "nfc_composite": m.composite_key,
                "title_identity": m.title_ref.identity,
                "author_identity": m.author_ref.identity,
            }
            for m in sorted(self.members, key=lambda item: item.signed_order)
        ]

    def referenced_identities(self):
        """组引用到的全部原字段身份（题名 + 人名）。"""
        identities = set()
        for member in self.members:
            identities.add(member.title_ref.identity)
            identities.add(member.author_ref.identity)
        return identities

    def display_collision_check(self):
        """演示“显示值相同 ≠ 同一次编目”。

        返回按 NFC 显示值聚合后的身份列表：同一显示值下若出现多个
        身份，明确列出，禁止合并。
        """
        buckets = {}
        for member in self.members:
            for ref in (member.title_ref, member.author_ref):
                buckets.setdefault(ref.nfc_key, set()).add(ref.identity)
        return {
            display: sorted(identities)
            for display, identities in buckets.items()
            if len(identities) > 1
        }


def build_signed_groups(field_index):
    """按题面构造两个已签校勘组。

    * ``G1``：甲、乙两卷的 é 题名/人名（两种编码来源，NFC 后同形）；
    * ``G2``：丙卷的 ASCII 题名与同名重复 245（同显示值、不同原字段）。

    ``field_index`` 由回读层提供，键为
    ``(volume_id, tag, occurrence, subfield)``。
    """

    def ref(volume_id, tag, occurrence, subfield):
        return field_index[(volume_id, tag, occurrence, subfield)]

    g1 = CollationGroup("G1", "é 题名/人名跨卷校勘组（甲 MARC-8 × 乙 UTF-8）")
    g1.add(
        GroupMember(
            volume_id="JIA",
            title_ref=ref("JIA", "245", 0, "a"),
            author_ref=ref("JIA", "100", 0, "a"),
            signed_order=1,
        )
    )
    g1.add(
        GroupMember(
            volume_id="YI",
            title_ref=ref("YI", "245", 0, "a"),
            author_ref=ref("YI", "100", 0, "a"),
            signed_order=2,
        )
    )

    g2 = CollationGroup("G2", "ASCII 题名校勘组（丙卷含同名重复字段）")
    g2.add(
        GroupMember(
            volume_id="BING",
            title_ref=ref("BING", "245", 0, "a"),
            author_ref=ref("BING", "100", 0, "a"),
            signed_order=1,
        )
    )
    g2.add(
        GroupMember(
            volume_id="BING",
            title_ref=ref("BING", "245", 1, "a"),
            author_ref=ref("BING", "100", 0, "a"),
            signed_order=2,
        )
    )
    return {"G1": g1, "G2": g2}
