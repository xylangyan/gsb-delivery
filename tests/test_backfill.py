import pytest

from ftfy import TextFixerConfig
from ftfy.backfill import (
    EditableRange,
    RangeDisagreement,
    ReplacementOption,
    preview_backfill,
)

CONFIG = TextFixerConfig(
    unescape_html=True,
    restore_byte_a0=False,
    replace_lossy_sequences=False,
    decode_inconsistent_utf8=False,
)

FIELD = "CafÃ© | I | E".encode("utf-8")
CLEANED = "Café | С | Ѐ"
I_POS = FIELD.index(b"I")
E_POS = FIELD.index(b"E")

# The approved spellings from the cataloging example: the first code can be
# written as an HTML entity pair or as Turkish-looking mojibake, the second
# as two different single-byte mojibake spellings.
RANGE_1 = EditableRange(
    I_POS,
    I_POS + 1,
    (
        ReplacementOption("&ETH;&#161;", 0),
        ReplacementOption("Ğ¡", 2),
    ),
)
RANGE_2 = EditableRange(
    E_POS,
    E_POS + 1,
    (
        ReplacementOption("Ğ€", 0),
        ReplacementOption("Ð€", 1),
    ),
)


def test_each_range_separately():
    # Each range on its own reads back with its cost-0 spelling.
    preview = preview_backfill(FIELD, [RANGE_1], "Café | С | E", CONFIG)
    assert preview.status == "ready"
    assert preview.total_cost == 0
    assert preview.choices == ("&ETH;&#161;",)
    assert preview.backfill_bytes == "CafÃ© | &ETH;&#161; | E".encode("utf-8")

    preview = preview_backfill(FIELD, [RANGE_2], "Café | I | Ѐ", CONFIG)
    assert preview.status == "ready"
    assert preview.total_cost == 0
    assert preview.choices == ("Ğ€",)
    assert preview.backfill_bytes == "CafÃ© | I | Ğ€".encode("utf-8")


def test_both_ranges_together():
    # The cheapest spelling of each range is not globally consistent: ftfy
    # re-decodes the field with one consistent encoding, so the confirmed
    # text only reads back with the cost-1 spelling of the second range.
    preview = preview_backfill(FIELD, [RANGE_1, RANGE_2], CLEANED, CONFIG)
    assert preview.status == "ready"
    assert preview.total_cost == 1
    assert preview.choices == ("&ETH;&#161;", "Ð€")
    assert preview.backfill_bytes == "CafÃ© | &ETH;&#161; | Ð€".encode("utf-8")
    assert preview.disagreements == ()


def test_repriced_spelling_causes_tie():
    # When the supplier lowers the cost of 'Ğ¡' to 1, two distinct byte
    # strings read back at total cost 1, and both ranges disagree.
    range_1 = EditableRange(
        I_POS,
        I_POS + 1,
        (
            ReplacementOption("&ETH;&#161;", 0),
            ReplacementOption("Ğ¡", 1),
        ),
    )
    preview = preview_backfill(FIELD, [range_1, RANGE_2], CLEANED, CONFIG)
    assert preview.status == "needs_confirmation"
    assert preview.total_cost == 1
    assert preview.backfill_bytes is None
    assert preview.choices is None
    assert preview.disagreements == (
        RangeDisagreement(0, ("&ETH;&#161;", "Ğ¡")),
        RangeDisagreement(1, ("Ğ€", "Ð€")),
    )


def test_revoked_spellings_leave_record_unresolved():
    # Each range could still be fixed on its own, but the only remaining
    # combination does not read back, so the record stays to-be-checked.
    range_1 = EditableRange(I_POS, I_POS + 1, (ReplacementOption("&ETH;&#161;", 0),))
    range_2 = EditableRange(E_POS, E_POS + 1, (ReplacementOption("Ğ€", 0),))
    preview = preview_backfill(FIELD, [range_1, range_2], CLEANED, CONFIG)
    assert preview.status == "needs_review"
    assert preview.total_cost is None
    assert preview.backfill_bytes is None
    assert preview.choices is None
    assert preview.disagreements == ()


def test_unreachable_cleaned_text():
    preview = preview_backfill(FIELD, [RANGE_1, RANGE_2], "Café | X | Y", CONFIG)
    assert preview.status == "needs_review"


def test_range_without_options():
    preview = preview_backfill(FIELD, [(I_POS, I_POS + 1, ())], CLEANED, CONFIG)
    assert preview.status == "needs_review"


def test_no_ranges():
    # With nothing to rewrite, the original bytes either read back as the
    # cleaned text or the record stays to-be-checked.
    preview = preview_backfill(FIELD, [], "Café | I | E", CONFIG)
    assert preview.status == "ready"
    assert preview.total_cost == 0
    assert preview.backfill_bytes == FIELD
    assert preview.choices == ()

    preview = preview_backfill(FIELD, [], CLEANED, CONFIG)
    assert preview.status == "needs_review"


def test_invalid_utf8_outside_ranges():
    # Bytes outside the editable ranges are kept as-is; if they are not
    # valid UTF-8, no candidate can be read back.
    preview = preview_backfill(b"Caf\xe9 | I", [], "Café | I", CONFIG)
    assert preview.status == "needs_review"


def test_plain_tuple_input():
    ranges = [
        (I_POS, I_POS + 1, (("&ETH;&#161;", 0), ("Ğ¡", 2))),
        (E_POS, E_POS + 1, (("Ğ€", 0), ("Ð€", 1))),
    ]
    preview = preview_backfill(FIELD, ranges, CLEANED, CONFIG)
    assert preview.status == "ready"
    assert preview.total_cost == 1
    assert preview.choices == ("&ETH;&#161;", "Ð€")
    assert preview.backfill_bytes == "CafÃ© | &ETH;&#161; | Ð€".encode("utf-8")


def test_unsorted_ranges_keep_input_order():
    preview = preview_backfill(FIELD, [RANGE_2, RANGE_1], CLEANED, CONFIG)
    assert preview.status == "ready"
    assert preview.choices == ("Ð€", "&ETH;&#161;")
    assert preview.backfill_bytes == "CafÃ© | &ETH;&#161; | Ð€".encode("utf-8")


def test_duplicate_spellings_are_deduplicated():
    # Two spellings that encode to the same bytes are one outcome; the
    # cheaper one represents them.
    field = "J | I".encode("utf-8")
    ranges = [
        (4, 5, (("&#1057;", 5), ("&#1057;", 0))),
    ]
    preview = preview_backfill(field, ranges, "J | С", CONFIG)
    assert preview.status == "ready"
    assert preview.total_cost == 0
    assert preview.choices == ("&#1057;",)


def test_default_config():
    # The config argument is optional and defaults to TextFixerConfig().
    preview = preview_backfill("schÃ¶n".encode("utf-8"), [], "schön")
    assert preview.status == "ready"
    assert preview.backfill_bytes == "schÃ¶n".encode("utf-8")


def make_journal_record(num_codes, option_sets):
    """
    Build a merged-journal record: a plain-ASCII title followed by
    `num_codes` one-byte branch codes, with per-range options taken from
    `option_sets` (a mapping from range index to its options, or a default).
    """
    parts = ["J"] + ["I"] * num_codes
    field = " | ".join(parts).encode("utf-8")
    cleaned = " | ".join(["J"] + ["С"] * num_codes)
    ranges = []
    pos = 0
    code_index = 0
    for part in parts:
        if part == "I":
            start = field.index(b"I", pos)
            options = option_sets.get(code_index, option_sets["default"])
            ranges.append((start, start + 1, options))
            pos = start + 1
            code_index += 1
    return field, cleaned, ranges


def test_merged_journal_record():
    # A merged record with 120 branch codes. Every range allows a
    # context-free HTML entity (cost 0) or a mojibake spelling (cost 1);
    # every tenth range only allows the entity, at a higher cost.
    num_codes = 120
    option_sets = {
        "default": (("&#1057;", 0), ("Ð¡", 1)),
    }
    for index in range(0, num_codes, 10):
        option_sets[index] = (("&#1057;", 3),)
    field, cleaned, ranges = make_journal_record(num_codes, option_sets)

    preview = preview_backfill(field, ranges, cleaned, CONFIG)
    assert preview.status == "ready"
    # 12 ranges at cost 3, the remaining 108 at cost 0
    assert preview.total_cost == 36
    assert preview.choices == ("&#1057;",) * num_codes
    expected = " | ".join(["J"] + ["&#1057;"] * num_codes).encode("utf-8")
    assert preview.backfill_bytes == expected
    assert preview.disagreements == ()


def test_merged_journal_record_with_ties():
    # The same kind of record, but two ranges have equally cheap spellings.
    # Only those ranges should be reported as disagreeing.
    num_codes = 120
    tied = (("&#1057;", 0), ("&Scy;", 0))
    option_sets = {
        "default": (("&#1057;", 0), ("Ð¡", 1)),
        5: tied,
        77: tied,
    }
    field, cleaned, ranges = make_journal_record(num_codes, option_sets)

    preview = preview_backfill(field, ranges, cleaned, CONFIG)
    assert preview.status == "needs_confirmation"
    assert preview.total_cost == 0
    assert preview.disagreements == (
        RangeDisagreement(5, ("&#1057;", "&Scy;")),
        RangeDisagreement(77, ("&#1057;", "&Scy;")),
    )


def test_merged_journal_record_all_tied():
    # Every range of a 100-code record has two equally cheap spellings, and
    # every combination reads back. The tie analysis must still be exact:
    # every range disagrees, showing the spellings that appear.
    num_codes = 100
    option_sets = {"default": (("&#1057;", 0), ("&Scy;", 0))}
    field, cleaned, ranges = make_journal_record(num_codes, option_sets)

    preview = preview_backfill(field, ranges, cleaned, CONFIG)
    assert preview.status == "needs_confirmation"
    assert preview.total_cost == 0
    assert preview.disagreements == tuple(
        RangeDisagreement(index, ("&#1057;", "&Scy;"))
        for index in range(num_codes)
    )


def test_overlapping_ranges_rejected():
    ranges = [(0, 2, (("x", 0),)), (1, 3, (("y", 0),))]
    with pytest.raises(ValueError):
        preview_backfill(FIELD, ranges, CLEANED, CONFIG)


def test_out_of_bounds_range_rejected():
    ranges = [(0, len(FIELD) + 1, (("x", 0),))]
    with pytest.raises(ValueError):
        preview_backfill(FIELD, ranges, CLEANED, CONFIG)


def test_negative_cost_rejected():
    ranges = [(I_POS, I_POS + 1, (("x", -1),))]
    with pytest.raises(ValueError):
        preview_backfill(FIELD, ranges, CLEANED, CONFIG)


def test_text_instead_of_bytes_rejected():
    with pytest.raises(TypeError):
        preview_backfill("CafÃ© | I | E", [], CLEANED, CONFIG)
