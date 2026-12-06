# SPDX-License-Identifier: MIT OR Apache-2.0
# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the MIT License.  See the LICENSE file in the root of this
# repository for complete details.

from __future__ import annotations

import itertools

import pytest

from structlog.logfmt_sidecar import (
    ABSENT,
    MISSING,
    InvalidOrdinalError,
    InvalidStructureError,
    LogfmtSidecar,
    LogfmtSidecarError,
    LogfmtSidecarIndex,
    LogfmtTicket,
    UnrecognizedLineError,
    count_explanations,
    decode_ordinal,
    encode_ordinal,
)


def make_sidecar(drop_missing=False):
    return LogfmtSidecar(
        key_order=["slot", "ok", "note"],
        fields={
            "slot": [MISSING, None, ""],
            "ok": [False, "false"],
            "note": ["\n", "\\n"],
        },
        drop_missing=drop_missing,
        bool_as_flag=False,
    )


class TestSpecExample:
    def test_line_is_exactly_the_rendered_line(self):
        """
        slot= ok=false note=\\n needs 12 explanations and 4 bits.
        """
        s = make_sidecar()
        line = s.render({"slot": "", "ok": False, "note": "\n"})

        assert "slot= ok=false note=\\n" == line
        assert 12 == s.count(line)
        assert 4 == s.bit_width(line)

    def test_every_handle_round_trips(self):
        """
        Every ordinal of the 12 explanations decodes to its own structure.
        """
        s = make_sidecar()
        line = "slot= ok=false note=\\n"
        structures = [
            {
                key: value
                for key, value in zip(s.key_order, combo, strict=True)
                if value is not MISSING
            }
            for combo in itertools.product(
                *[s.ticket.candidates(key) for key in s.key_order]
            )
        ]

        seen = set()
        for structure in structures:
            bits = s.encode(line, structure)
            assert 4 == len(bits)
            assert structure == s.decode(line, bits)
            seen.add(bits)

        assert {format(i, "04b") for i in range(12)} == seen

    def test_drop_missing_narrows_the_line(self):
        """
        With drop_missing on, slot= can only be the empty string: 4 / 2 bits.
        """
        s = make_sidecar(drop_missing=True)
        line = "slot= ok=false note=\\n"

        assert 4 == s.count(line)
        assert 2 == s.bit_width(line)

        structures = [
            {
                key: value
                for key, value in zip(s.key_order, combo, strict=True)
                if value is not MISSING
            }
            for combo in itertools.product(
                *[s.ticket.candidates(key) for key in s.key_order]
            )
            if s.render(
                {
                    key: value
                    for key, value in zip(s.key_order, combo, strict=True)
                    if value is not MISSING
                }
            )
            == line
        ]

        assert 4 == len(structures)
        assert "00" == s.encode(line, structures[0])
        assert "11" == s.encode(line, structures[-1])

        for structure in structures:
            bits = s.encode(line, structure)
            assert structure == s.decode(line, bits)

    def test_leading_space_makes_newline_and_backslash_n_differ(self):
        """
        With a leading space, real newlines and literal backslash-n no longer
        collide under the renderer's actual quoting rules.
        """
        s = LogfmtSidecar(
            key_order=["slot", "ok", "note"],
            fields={
                "slot": [MISSING, None, ""],
                "ok": [MISSING, None, "", False, "false"],
                "note": [" \n", " \\n"],
            },
            bool_as_flag=False,
        )
        real = s.render({"note": " \n"})
        literal = s.render({"note": " \\n"})

        assert 'slot= ok= note=" \\n"' == real
        assert 'slot= ok= note=" \\\\n"' == literal
        assert real != literal

        assert {"note": " \n"} == s.decode(
            real, s.encode(real, {"note": " \n"})
        )
        assert {"note": " \\n"} == s.decode(
            literal, s.encode(literal, {"note": " \\n"})
        )

    def test_single_explanation_needs_no_bits(self):
        s = LogfmtSidecar(
            key_order=["a"], fields={"a": ["only"]}, bool_as_flag=False
        )
        line = "a=only"

        assert 1 == s.count(line)
        assert 0 == s.bit_width(line)
        assert "" == s.encode(line, {"a": "only"})
        assert {"a": "only"} == s.decode(line, "")

    def test_repeated_identical_lines_keep_independent_ordinals(self):
        s = make_sidecar()
        line = "slot= ok=false note=\\n"

        first = s.encode(line, {"slot": "", "ok": False, "note": "\n"})
        second = s.encode(line, {"slot": None, "ok": "false", "note": "\\n"})

        assert first != second
        assert {"slot": "", "ok": False, "note": "\n"} == s.decode(line, first)
        assert {"slot": None, "ok": "false", "note": "\\n"} == s.decode(
            line, second
        )


class TestCandidates:
    def test_duplicate_values_collapse(self):
        s = LogfmtSidecar(
            key_order=["a"],
            fields={"a": ["x", "x"]},
            bool_as_flag=False,
        )

        assert ("x",) == s.ticket.candidates("a")

    def test_bool_and_text_with_same_rendering_stay_distinct(self):
        s = LogfmtSidecar(
            key_order=["a"],
            fields={"a": [False, "false"]},
            bool_as_flag=False,
        )
        line = "a=false"

        assert 2 == s.count(line)
        assert 1 == s.bit_width(line)
        assert "0" == s.encode(line, {"a": False})
        assert "1" == s.encode(line, {"a": "false"})
        assert {"a": False} == s.decode(line, "0")
        assert {"a": "false"} == s.decode(line, "1")

    def test_int_and_text_are_distinct(self):
        s = LogfmtSidecar(
            key_order=["a"], fields={"a": [7, "7"]}, bool_as_flag=False
        )
        line = "a=7"

        assert 2 == s.count(line)
        assert {"a": 7} == s.decode(line, s.encode(line, {"a": 7}))
        assert {"a": "7"} == s.decode(line, s.encode(line, {"a": "7"}))

    @pytest.mark.parametrize("value", [1.5, b"x", [1], {"a": 1}, object()])
    def test_only_plain_values(self, value):
        with pytest.raises(TypeError, match="invalid sidecar candidate"):
            LogfmtSidecar(key_order=["a"], fields={"a": [value]})

    def test_missing_is_distinct_from_none(self):
        s = LogfmtSidecar(
            key_order=["a"],
            fields={"a": [MISSING, None]},
            bool_as_flag=False,
        )

        assert ("a=", "a=") == tuple(
            s._render_candidate("a", c) for c in s.ticket.candidates("a")
        )
        assert 2 == s.count("a=")

    def test_extra_field_rejected(self):
        with pytest.raises(ValueError, match="not in key_order"):
            LogfmtSidecar(key_order=["a"], fields={"a": ["x"], "b": ["y"]})

    def test_duplicate_key_rejected(self):
        with pytest.raises(ValueError, match="duplicate keys"):
            LogfmtSidecar(key_order=["a", "a"], fields={"a": ["x"]})

    def test_empty_candidates_rejected(self):
        with pytest.raises(ValueError, match="no candidates"):
            LogfmtSidecar(key_order=["a"], fields={"a": []})


class TestErrors:
    def test_unrecognized_line(self):
        s = make_sidecar()

        with pytest.raises(UnrecognizedLineError, match="no permitted"):
            s.analyze("totally different")
        assert 0 == s.count("totally different")
        assert None is s.try_decode("totally different", "")

    def test_bad_bit_length(self):
        s = make_sidecar()
        line = "slot= ok=false note=\\n"

        with pytest.raises(InvalidOrdinalError, match="expected 4"):
            s.decode(line, "0")
        with pytest.raises(InvalidOrdinalError, match="expected 4"):
            s.decode(line, "00000")
        with pytest.raises(InvalidOrdinalError, match="expected 4"):
            s.decode(line, "00x0")

    def test_ordinal_out_of_range(self):
        s = make_sidecar()
        line = "slot= ok=false note=\\n"

        with pytest.raises(InvalidOrdinalError, match="out of range"):
            s.decode(line, "1100")

    def test_no_bits_allowed_for_single_explanation(self):
        s = LogfmtSidecar(
            key_order=["a"], fields={"a": ["x"]}, bool_as_flag=False
        )

        with pytest.raises(InvalidOrdinalError, match="needs no sidecar bits"):
            s.decode("a=x", "0")

    def test_structure_not_permitted(self):
        s = make_sidecar()

        with pytest.raises(InvalidStructureError, match="isn't a candidate"):
            s.encode("slot= ok=false note=\\n", {"slot": "nope", "ok": False})

        with pytest.raises(InvalidStructureError, match="doesn't render"):
            s.encode("slot= ok= note=", {"ok": False, "note": "\\n"})

    def test_unknown_structure_key(self):
        s = make_sidecar()

        with pytest.raises(InvalidStructureError, match="not in the ticket"):
            s.encode("a", {"slot": "", "extra": 1})

    def test_line_must_be_str(self):
        s = make_sidecar()

        with pytest.raises(TypeError, match="line must be str"):
            s.count(b"a")

    def test_error_hierarchy(self):
        assert issubclass(LogfmtSidecarError, ValueError)

    def test_from_dict(self):
        s = LogfmtSidecar(
            {
                "key_order": ["a"],
                "fields": {"a": [MISSING, None, ""]},
                "bool_as_flag": False,
            }
        )

        assert 3 == s.count("a=")

    def test_from_dict_unknown_key(self):
        with pytest.raises(ValueError, match="unknown ticket keys"):
            LogfmtTicket.from_dict(
                {"key_order": ["a"], "fields": {"a": ["x"]}, "nope": 1}
            )


class TestWideTickets:
    def test_does_not_enumerate_product(self):
        """
        A hundred columns of seven candidates each would be ~5e83 structures;
        counting stays prefix-pruned and exact.
        """
        keys = [f"k{i}" for i in range(100)]
        fields = {
            key: [MISSING, None, "", "x", 1, False, "false"] for key in keys
        }
        s = LogfmtSidecar(key_order=keys, fields=fields)

        line = s.render({})
        # Per column, only MISSING, None, and "" render as ``kN=``.
        expected = 3 ** len(keys)

        assert expected == s.count(line)
        assert 0 == s.count("k0= k1=")

        structure = dict.fromkeys(keys, "x")
        assert s.render(structure) != line

    def test_wide_round_trip(self):
        keys = [f"k{i}" for i in range(50)]
        fields = {key: [MISSING, None, "", "x"] for key in keys}
        s = LogfmtSidecar(key_order=keys, fields=fields)

        structure = dict.fromkeys(keys, "")
        line, bits = s.encode_structure(structure)

        assert structure == s.decode(line, bits)
        # k0= k1= ... k49= with four candidates per column: 3^50.
        assert 3**50 == s.count(line)

    def test_aliases(self):
        s = make_sidecar()

        assert s.count("slot= ok=false note=\\n") == count_explanations(
            s, "slot= ok=false note=\\n"
        )
        assert "0000" == encode_ordinal(
            s,
            "slot= ok=false note=\\n",
            {"ok": False, "note": "\n"},
        )
        assert {"ok": False, "note": "\n"} == decode_ordinal(
            s, "slot= ok=false note=\\n", "0000"
        )

    def test_index_wrapper(self):
        index = LogfmtSidecarIndex(
            key_order=["a"], fields={"a": [False, "false"]}, bool_as_flag=False
        )

        assert 2 == index.count("a=false")
        assert {"a": False} == index.decode("a=false", "0")
        assert None is index.try_decode("a=false", "1x")

    def test_absent_alias(self):
        assert ABSENT is MISSING
