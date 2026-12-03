"""Merge old and new archive fonts under the approval-sheet rules.

The stock merger can only keep one locl substitution per old glyph name:
both locked codepoints nominally point at ``box``, so a naive merge keeps
``box -> paintP`` for U+E001 and drops the U+E002 conflict (logged), leaving
both codepoints on one symbol.

Minimum-new-glyph strategy (one glyph added to the merged font):

* Run the ordinary merge with the old archive first, so its glyph order is
  the base and ``box`` keeps its locked GID 1.
* Append a single alias glyph ``boxQ`` copied from ``box`` (identical
  outline coordinates and advance) and put the nominal U+E002 mapping on it.
* Extend the synthesized cyrl/dflt single-subst locl with ``boxQ -> paintQ``
  alongside the merger's own ``box -> paintP``.
* Pin the U+E002 U+FE0F variation entry explicitly to the original ``box``;
  a default entry would follow the nominal remapping to ``boxQ``, which the
  approval sheet explicitly rejects.

Single-codepoint merges exercise each locl replacement on its own; the
pre-surgery naive merge is saved as the failing control.
"""

import logging
import os
from fontTools import ttLib
from fontTools.merge import Merger
from fontTools.pens.recordingPen import RecordingPen
from fontTools.pens.ttGlyphPen import TTGlyphPen

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")
OUT_DIR = os.path.join(HERE, "out")

SELECTOR = 0xFE0F
E001 = 0xE001
E002 = 0xE002


def append_box_alias(font, source_name, alias_name):
    recording = RecordingPen()
    font.getGlyphSet()[source_name].draw(recording)
    tt_pen = TTGlyphPen(font.getGlyphSet())
    recording.replay(tt_pen)
    font["glyf"][alias_name] = tt_pen.glyph()
    order = list(font.getGlyphOrder())
    if alias_name not in order:
        order.append(alias_name)
    font.setGlyphOrder(order)
    font["hmtx"].metrics[alias_name] = font["hmtx"].metrics[source_name]
    font["maxp"].numGlyphs = len(order)


def cyrl_locl_single_subst(font):
    gsub = font["GSUB"].table
    script = next(
        record.Script
        for record in gsub.ScriptList.ScriptRecord
        if record.ScriptTag == "cyrl"
    )
    feature_records = gsub.FeatureList.FeatureRecord
    locl_indices = [
        index
        for index in script.DefaultLangSys.FeatureIndex
        if feature_records[index].FeatureTag == "locl"
    ]
    assert len(locl_indices) == 1
    feature = feature_records[locl_indices[0]].Feature
    lookups = [gsub.LookupList.Lookup[i] for i in feature.LookupListIndex]
    assert all(lookup.LookupType == 1 for lookup in lookups)
    subst_tables = [st for lookup in lookups for st in lookup.SubTable]
    assert len(subst_tables) == 1
    return subst_tables[0]


def pin_explicit_uvs(font, codepoint, glyph_name, selector=SELECTOR):
    for subtable in font["cmap"].tables:
        if subtable.format == 14:
            subtable.uvsDict = {selector: [(codepoint, glyph_name)]}
            return
    raise AssertionError("no format 14 UVS subtable found")


def merge_with_warnings(paths):
    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("fontTools.merge")
    handler = Handler()
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        merged = Merger().merge(paths)
    finally:
        logger.removeHandler(handler)
    return merged, records


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    old_path = os.path.join(FONT_DIR, "old_archive.ttf")
    new_path = os.path.join(FONT_DIR, "new_archive.ttf")
    new_p_path = os.path.join(FONT_DIR, "new_archive_P.ttf")
    new_q_path = os.path.join(FONT_DIR, "new_archive_Q.ttf")

    merged, records = merge_with_warnings([old_path, new_path])

    naive_path = os.path.join(OUT_DIR, "control_naive_merge.ttf")
    merged.save(naive_path)

    append_box_alias(merged, "box", "boxQ")
    for subtable in merged["cmap"].tables:
        if subtable.isUnicode() and E002 in subtable.cmap:
            subtable.cmap[E002] = "boxQ"
    subst = cyrl_locl_single_subst(merged)
    assert subst.mapping == {"box": "paintP"}
    subst.mapping["boxQ"] = "paintQ"
    pin_explicit_uvs(merged, E002, "box")

    merged_path = os.path.join(OUT_DIR, "merged_archive.ttf")
    merged.save(merged_path)

    withdrawn = ttLib.TTFont(merged_path)
    for subtable in withdrawn["cmap"].tables:
        if subtable.format == 14:
            subtable.ensureDecompiled()
            subtable.uvsDict = {SELECTOR: [(E002, None)]}
    withdrawn_path = os.path.join(OUT_DIR, "control_permission_withdrawn.ttf")
    withdrawn.save(withdrawn_path)

    p_only, p_records = merge_with_warnings([old_path, new_p_path])
    p_only_path = os.path.join(OUT_DIR, "merged_P_only.ttf")
    p_only.save(p_only_path)

    q_only, q_records = merge_with_warnings([old_path, new_q_path])
    q_only_path = os.path.join(OUT_DIR, "merged_Q_only.ttf")
    q_only.save(q_only_path)

    print("delivered:", merged_path)
    print("P-only control:", p_only_path, "warnings:", p_records)
    print("Q-only control:", q_only_path, "warnings:", q_records)
    print("withdrawn-permission control (not delivered):", withdrawn_path)
    print("naive control (not delivered):", naive_path)
    for message in records:
        print("naive-merge log:", message)


if __name__ == "__main__":
    main()
