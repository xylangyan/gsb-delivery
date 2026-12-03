"""Acceptance checks and sign-off record.

Reopens every produced font with TTFont and cross-checks, against the two
source archives, the actual glyph IDs and drawing provenance reached through:

1. the real nominal cmap;
2. the U+FE0F variation record;
3. the cyrl default-language single-substitution locl applied on top.
"""

import os
from fontTools import ttLib
from fontTools.pens.recordingPen import RecordingPen

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")
OUT_DIR = os.path.join(HERE, "out")

E001 = 0xE001
E002 = 0xE002
SELECTOR = 0xFE0F


def drawing(font, glyph_name):
    pen = RecordingPen()
    font.getGlyphSet()[glyph_name].draw(pen)
    return pen.value


def cyrl_dflt_locl(font):
    gsub = font["GSUB"].table
    script = next(
        record.Script
        for record in gsub.ScriptList.ScriptRecord
        if record.ScriptTag == "cyrl"
    )
    assert script.DefaultLangSys is not None
    feature_records = gsub.FeatureList.FeatureRecord
    locl = next(
        feature_records[index].Feature
        for index in script.DefaultLangSys.FeatureIndex
        if feature_records[index].FeatureTag == "locl"
    )
    lookups = [gsub.LookupList.Lookup[i] for i in locl.LookupListIndex]
    assert all(lookup.LookupType == 1 for lookup in lookups)
    mappings = {}
    for lookup in lookups:
        for subtable in lookup.SubTable:
            mappings.update(subtable.mapping)
    return mappings


def uvs_entry(font, codepoint, selector=SELECTOR):
    for subtable in font["cmap"].tables:
        if subtable.format == 14:
            for cp, glyph_name in subtable.uvsDict.get(selector, []):
                if cp == codepoint:
                    return glyph_name
    return None


def resolve_uvs(font, codepoint, selector=SELECTOR):
    glyph_name = uvs_entry(font, codepoint, selector)
    if glyph_name is None:
        glyph_name = font.getBestCmap()[codepoint]
    return glyph_name


def apply_locl(mapping, glyph_name):
    return mapping.get(glyph_name, glyph_name)


def line(lines, text=""):
    lines.append(text)


def main():
    old = ttLib.TTFont(os.path.join(FONT_DIR, "old_archive.ttf"))
    new = ttLib.TTFont(os.path.join(FONT_DIR, "new_archive.ttf"))
    delivered = ttLib.TTFont(os.path.join(OUT_DIR, "merged_archive.ttf"))
    p_only = ttLib.TTFont(os.path.join(OUT_DIR, "merged_P_only.ttf"))
    q_only = ttLib.TTFont(os.path.join(OUT_DIR, "merged_Q_only.ttf"))
    naive = ttLib.TTFont(os.path.join(OUT_DIR, "control_naive_merge.ttf"))
    withdrawn = ttLib.TTFont(
        os.path.join(OUT_DIR, "control_permission_withdrawn.ttf")
    )

    old_box_gid = old.getGlyphID("box")
    lines = []
    line(lines, "签收记录  archive merge U+E001 / U+E002")
    line(lines, "=" * 60)

    line(lines, "一、可重开性（TTFont 重开短卷）")
    for tag, font in (
        ("old_archive.ttf", old),
        ("new_archive.ttf", new),
        ("merged_archive.ttf", delivered),
        ("merged_P_only.ttf", p_only),
        ("merged_Q_only.ttf", q_only),
        ("control_naive_merge.ttf", naive),
        ("control_permission_withdrawn.ttf", withdrawn),
    ):
        line(
            lines,
            f"  {tag:24s} 重开OK  字形数={len(font.getGlyphOrder())}  "
            f"unitsPerEm={font['head'].unitsPerEm}",
        )

    line(lines)
    line(lines, "二、真正的名义 cmap（合卷）")
    cmap = delivered.getBestCmap()
    for cp in (E001, E002):
        name = cmap[cp]
        line(
            lines,
            f"  U+{cp:04X} -> {name:8s} GID={delivered.getGlyphID(name)}",
        )
    assert delivered.getGlyphID(cmap[E001]) == old_box_gid == 1
    assert cmap[E002] == "boxQ"

    line(lines)
    line(lines, "三、变体记录 U+E002 U+FE0F")
    raw = uvs_entry(delivered, E002)
    resolved = resolve_uvs(delivered, E002)
    line(lines, f"  显式条目（非默认）: {raw!r} -> GID={delivered.getGlyphID(resolved)}")
    assert raw == "box"
    assert delivered.getGlyphID(resolved) == old_box_gid == 1
    line(lines, f"  旧卷原条目为默认条目（{uvs_entry(old, E002)!r}），实际同样到 box GID={old_box_gid}")
    line(lines, f"  朴素合卷对照条目: {uvs_entry(naive, E002)!r}（默认，随名义映射漂移，不签收）")

    line(lines)
    line(lines, "四、cyrl 默认语言单替换 locl（编译后实际字形）")
    mapping = cyrl_dflt_locl(delivered)
    for source, target in sorted(mapping.items()):
        line(
            lines,
            f"  {source:8s} -> {target:8s} "
            f"GID {delivered.getGlyphID(source)} -> {delivered.getGlyphID(target)}",
        )
    for cp in (E001, E002):
        nominal = cmap[cp]
        actual = apply_locl(mapping, nominal)
        line(
            lines,
            f"  新台验收 U+{cp:04X}: 名义 {nominal:8s} 经 locl 后 -> "
            f"{actual:8s} GID={delivered.getGlyphID(actual)}",
        )
    assert apply_locl(mapping, cmap[E001]) == "paintP"
    assert apply_locl(mapping, cmap[E002]) == "paintQ"

    line(lines)
    line(lines, "五、锁住的实际 GID（旧卷编号在合卷中不变）")
    locked = [
        ("U+E001 名义", old.getGlyphID(old.getBestCmap()[E001]),
         delivered.getGlyphID(cmap[E001])),
        ("U+E002+FE0F", old_box_gid, delivered.getGlyphID(resolve_uvs(delivered, E002))),
    ]
    for label, source_gid, merged_gid in locked:
        status = "OK" if source_gid == merged_gid else "FAIL"
        line(lines, f"  {label:14s} 旧卷GID={source_gid}  合卷GID={merged_gid}  [{status}]")
        assert source_gid == merged_gid

    line(lines)
    line(lines, "六、图样来源（轮廓指令与 advance 对照）")
    provenance = [
        ("box", drawing(old, "box"), old["hmtx"].metrics["box"], "旧卷 box"),
        ("boxQ", drawing(delivered, "boxQ"), delivered["hmtx"].metrics["boxQ"],
         "新增别名（旧卷 box 副本）"),
        ("paintP", drawing(new, "paintP"), new["hmtx"].metrics["paintP"], "新卷 paintP"),
        ("paintQ", drawing(new, "paintQ"), new["hmtx"].metrics["paintQ"], "新卷 paintQ"),
    ]
    for name, source_drawing, source_metrics, source in provenance:
        same_drawing = drawing(delivered, name) == source_drawing
        same_metrics = delivered["hmtx"].metrics[name] == source_metrics
        line(
            lines,
            f"  {name:8s} 轮廓一致={same_drawing}  advance一致={same_metrics}  来源: {source}",
        )
        assert same_drawing and same_metrics
    assert drawing(delivered, "boxQ") == drawing(delivered, "box")
    assert delivered["hmtx"].metrics["boxQ"] == delivered["hmtx"].metrics["box"]

    line(lines)
    line(lines, "七、单码位对照合档（各自只放一种 locl 替换）")
    for tag, font, cp, expected in (
        ("merged_P_only.ttf", p_only, E001, "paintP"),
        ("merged_Q_only.ttf", q_only, E002, "paintQ"),
    ):
        single_mapping = cyrl_dflt_locl(font)
        nominal = font.getBestCmap()[cp]
        actual = apply_locl(single_mapping, nominal)
        line(
            lines,
            f"  {tag:20s} U+{cp:04X} {nominal} -> locl -> {actual} "
            f"GID={font.getGlyphID(actual)}  替换表={single_mapping}",
        )
        assert actual == expected

    line(lines)
    line(lines, "八、朴素合卷失败对照（未做签批修补，不出件）")
    naive_mapping = cyrl_dflt_locl(naive)
    for cp in (E001, E002):
        nominal = naive.getBestCmap()[cp]
        actual = apply_locl(naive_mapping, nominal)
        line(
            lines,
            f"  U+{cp:04X} 名义 {nominal} 经 locl 后 -> {actual}（两码位塌缩到同一新符号）",
        )
    line(lines, "  合并器日志: Dropped mapping from codepoint 0XE002 to glyphId 'paintQ'")

    line(lines)
    line(lines, "九、撤回变体许可对照（默认条目随名义映射漂移，不出件）")
    withdrawn_raw = uvs_entry(withdrawn, E002)
    withdrawn_glyph = resolve_uvs(withdrawn, E002)
    withdrawn_gid = withdrawn.getGlyphID(withdrawn_glyph)
    line(
        lines,
        f"  默认条目 {withdrawn_raw!r} 令 U+E002 U+FE0F 实际到 "
        f"{withdrawn_glyph} GID={withdrawn_gid}（锁定要求 box GID=1）",
    )
    assert withdrawn_raw is None
    assert withdrawn_glyph == "boxQ"
    assert withdrawn_gid != old_box_gid
    line(lines, "  结论: 撤回显式 box 条目许可即失守，故本件按签批保留显式 box 条目。")

    line(lines)
    line(lines, "结论: 仅新增 1 个字形 boxQ（box 的同坐标同 advance 别名）；")
    line(lines, "      box 锁定 GID 1 不变，变体条目已显式钉到 box，cyrl locl 双替换验收通过。")

    record = os.path.join(OUT_DIR, "signoff.txt")
    with open(record, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print("\nrecord written:", record)


if __name__ == "__main__":
    main()
