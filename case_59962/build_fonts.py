"""Build the two archive TrueType fonts (and single-codepoint new-archive variants).

All fonts share unitsPerEm=1000 and carry simple glyf outlines so the ordinary
fontTools merge path applies.  The new archive ships an empty cyrl/dflt locl
feature as a scaffold: the merger fills it with the synthesized single-subst
locl when nominal cmap conflicts are found.
"""

import os
from fontTools import ttLib
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib.tables import otTables
from fontTools.ttLib.tables._g_l_y_f import Glyph

UPEM = 1000
ADVANCE = 600
HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")


def rect_glyph(x_min, y_min, x_max, y_max):
    pen = TTGlyphPen(None)
    pen.moveTo((x_min, y_min))
    pen.lineTo((x_max, y_min))
    pen.lineTo((x_max, y_max))
    pen.lineTo((x_min, y_max))
    pen.closePath()
    return pen.glyph()


def polygon_glyph(points):
    pen = TTGlyphPen(None)
    pen.moveTo(points[0])
    for point in points[1:]:
        pen.lineTo(point)
    pen.closePath()
    return pen.glyph()


def drawings():
    box = rect_glyph(100, 0, 500, 700)
    paint_p = polygon_glyph([(100, 0), (500, 0), (300, 700)])
    paint_q = polygon_glyph([(100, 0), (500, 0), (500, 400), (300, 700)])
    return box, paint_p, paint_q


def add_default_uvs(font, codepoint, selector=0xFE0F):
    uvs = ttLib.getTableModule("cmap").CmapSubtable.newSubtable(14)
    uvs.platformID = 0
    uvs.platEncID = 5
    uvs.language = 0
    uvs.cmap = {}
    uvs.uvsDict = {selector: [(codepoint, None)]}
    font["cmap"].tables.append(uvs)


def add_cyrl_locl_scaffold(font):
    gsub = otTables.GSUB()
    gsub.Version = 0x00010000

    lookup_list = otTables.LookupList()
    lookup_list.LookupCount = 0
    lookup_list.Lookup = []

    feature = otTables.Feature()
    feature.FeatureParams = None
    feature.LookupCount = 0
    feature.LookupListIndex = []

    feature_record = otTables.FeatureRecord()
    feature_record.FeatureTag = "locl"
    feature_record.Feature = feature

    feature_list = otTables.FeatureList()
    feature_list.FeatureCount = 1
    feature_list.FeatureRecord = [feature_record]

    langsys = otTables.DefaultLangSys()
    langsys.LookupOrder = None
    langsys.ReqFeatureIndex = 0xFFFF
    langsys.FeatureIndex = [0]
    langsys.FeatureCount = 1

    script = otTables.Script()
    script.DefaultLangSys = langsys
    script.LangSysCount = 0
    script.LangSysRecord = []

    script_record = otTables.ScriptRecord()
    script_record.ScriptTag = "cyrl"
    script_record.Script = script

    script_list = otTables.ScriptList()
    script_list.ScriptCount = 1
    script_list.ScriptRecord = [script_record]

    gsub.ScriptList = script_list
    gsub.FeatureList = feature_list
    gsub.LookupList = lookup_list

    table = ttLib.newTable("GSUB")
    table.table = gsub
    font["GSUB"] = table


def build_font(file_name, glyph_order, cmap, glyphs, with_uvs=False, with_gsub=False):
    fb = FontBuilder(unitsPerEm=UPEM)
    fb.setupGlyphOrder(glyph_order)
    fb.setupCharacterMap(cmap)
    fb.setupGlyf(glyphs)
    metrics = {name: (ADVANCE, 0) for name in glyph_order}
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader()
    fb.setupNameTable({"familyName": file_name, "styleName": "Regular"})
    fb.setupOS2()
    fb.setupPost()
    if with_uvs:
        add_default_uvs(fb.font, 0xE002)
    if with_gsub:
        add_cyrl_locl_scaffold(fb.font)
    path = os.path.join(FONT_DIR, file_name + ".ttf")
    fb.font.save(path)
    return path


def main():
    os.makedirs(FONT_DIR, exist_ok=True)
    box, paint_p, paint_q = drawings()
    empty = Glyph()

    old_path = build_font(
        "old_archive",
        [".notdef", "box"],
        {0xE001: "box", 0xE002: "box"},
        {".notdef": empty, "box": box},
        with_uvs=True,
    )

    new_glyphs = {
        ".notdef": Glyph(),
        "paintP": paint_p,
        "paintQ": paint_q,
    }
    new_path = build_font(
        "new_archive",
        [".notdef", "paintP", "paintQ"],
        {0xE001: "paintP", 0xE002: "paintQ"},
        new_glyphs,
        with_gsub=True,
    )

    new_p_path = build_font(
        "new_archive_P",
        [".notdef", "paintP"],
        {0xE001: "paintP"},
        {".notdef": Glyph(), "paintP": paint_p},
        with_gsub=True,
    )

    new_q_path = build_font(
        "new_archive_Q",
        [".notdef", "paintQ"],
        {0xE002: "paintQ"},
        {".notdef": Glyph(), "paintQ": paint_q},
        with_gsub=True,
    )

    for path in (old_path, new_path, new_p_path, new_q_path):
        print(path)


if __name__ == "__main__":
    main()
