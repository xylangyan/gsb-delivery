# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

from decimal import Decimal
import unittest

from . import tomllib


class AuditLog:
    """Conversion callback with an auditable side effect."""

    def __init__(self, factory=Decimal):
        self.tokens = []
        self.factory = factory

    def __call__(self, token):
        self.tokens.append(token)
        return self.factory(token.literal)


class TestFieldRules(unittest.TestCase):
    def test_array_of_tables_instance_flag(self):
        # Two [[lots]] batches write the same 1.20. The first batch
        # declares audit mode in its associated table (opened separately,
        # after quota); the second stays plain.
        doc = (
            '"limit.rate" = 1.20\n'
            "point = {rate = 1.20}\n"
            'note = "1.20"\n'
            "\n"
            "[limit]\n"
            "rate = 1.20\n"
            "\n"
            "[[lots]]\n"
            "quota = 1.20\n"
            "\n"
            "[lots.meta]\n"
            'mode = "audit"\n'
            "\n"
            "[[lots]]\n"
            "quota = 1.20\n"
        )
        audit = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit,
                requires={("meta", "mode"): "audit"},
            ),
            # Only the two-segment path limit.rate is permitted, not the
            # literal key "limit.rate".
            tomllib.FieldRule(path=("limit", "rate"), convert=audit),
        ]
        result = tomllib.loads(doc, field_rules=rules)

        # The selected value keeps its trailing zero.
        selected = result["lots"][0]["quota"]
        self.assertEqual(selected, Decimal("1.20"))
        self.assertEqual(str(selected), "1.20")
        # The unselected same value stays a plain float and cannot borrow
        # the selected position.
        unselected = result["lots"][1]["quota"]
        self.assertIsInstance(unselected, float)
        self.assertEqual(unselected, 1.2)
        # Real syntax handling: literal key, inline table key and plain
        # string are not matched by the rules above.
        self.assertIsInstance(result["limit.rate"], float)
        self.assertIsInstance(result["point"]["rate"], float)
        self.assertEqual(result["note"], "1.20")
        self.assertEqual(result["limit"]["rate"], Decimal("1.20"))

        # The audit callback fired exactly once per selected position, in
        # the order the numbers appear in the document.
        self.assertEqual(len(audit.tokens), 2)
        limit_token, quota_token = audit.tokens
        self.assertEqual(limit_token.path, ("limit", "rate"))
        self.assertEqual(quota_token.path, ("lots", 0, "quota"))
        for token in audit.tokens:
            self.assertEqual(token.kind, "float")
            self.assertEqual(token.literal, "1.20")
            # A reference pointing at the original bytes verifies the
            # trailing zero.
            self.assertIs(token.source, doc)
            end = token.pos + len(token.literal)
            self.assertEqual(token.source[token.pos : end], "1.20")
        # The two selected positions are distinct, and the unselected
        # 1.20 (second batch) is not among them.
        self.assertNotEqual(limit_token.pos, quota_token.pos)
        unselected_pos = doc.rindex("quota = 1.20") + len("quota = ")
        self.assertNotIn(
            unselected_pos, {limit_token.pos, quota_token.pos}
        )
        self.assertEqual(
            quota_token.pos, doc.index("quota = 1.20") + len("quota = ")
        )

    def test_mode_declared_after_quota_in_same_table(self):
        doc = (
            "[[lots]]\n"
            "quota = 1.20\n"
            'mode = "audit"\n'
            "[[lots]]\n"
            "quota = 1.20\n"
        )
        audit = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit,
                requires={"mode": "audit"},
            )
        ]
        result = tomllib.loads(doc, field_rules=rules)
        self.assertEqual(result["lots"][0]["quota"], Decimal("1.20"))
        self.assertIsInstance(result["lots"][1]["quota"], float)
        self.assertEqual(len(audit.tokens), 1)

    def test_occurrence_index_selects_instance(self):
        doc = "[[lots]]\nquota = 1.20\n[[lots]]\nquota = 1.20\n"
        audit = AuditLog()
        rules = [tomllib.FieldRule(path=("lots", 1, "quota"), convert=audit)]
        result = tomllib.loads(doc, field_rules=rules)
        self.assertIsInstance(result["lots"][0]["quota"], float)
        self.assertEqual(result["lots"][1]["quota"], Decimal("1.20"))
        self.assertEqual(len(audit.tokens), 1)
        self.assertEqual(audit.tokens[0].path, ("lots", 1, "quota"))

    def test_late_duplicate_key_keeps_native_error_and_no_audit(self):
        # A late assignment turns the already-read legal structure into a
        # duplicate key error.
        doc = (
            "[[lots]]\n"
            "quota = 1.20\n"
            'mode = "audit"\n'
            "\n"
            "[[lots]]\n"
            "quota = 1.20\n"
            "\n"
            "[extras]\n"
            "bonus = 0.5\n"
            "bonus = 0.7\n"
        )
        audit = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit,
                requires={"mode": "audit"},
            )
        ]
        with self.assertRaises(tomllib.TOMLDecodeError) as exc_info:
            tomllib.loads(doc, field_rules=rules)
        exc = exc_info.exception
        self.assertEqual(exc.msg, "Cannot overwrite a value")
        # tomli's native error position: end of the offending statement.
        self.assertEqual(exc.pos, doc.rindex("bonus") + len("bonus = 0.7"))
        # No audit residue from this failed document.
        self.assertEqual(audit.tokens, [])

    def test_syntax_error_keeps_native_error_and_no_audit(self):
        doc = "[[lots]]\nquota = 1.20\nmode = \"audit\"\n[[lots]]\nquota = \n"
        audit = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit,
                requires={"mode": "audit"},
            )
        ]
        with self.assertRaises(tomllib.TOMLDecodeError) as exc_info:
            tomllib.loads(doc, field_rules=rules)
        self.assertEqual(exc_info.exception.msg, "Invalid value")
        self.assertEqual(audit.tokens, [])

    def test_conflicting_rules_raise_before_any_callback(self):
        doc = "[[lots]]\nquota = 1.20\nmode = \"audit\"\n"
        audit_first = AuditLog()
        audit_second = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit_first,
                requires={"mode": "audit"},
            ),
            tomllib.FieldRule(path=("lots", 0, "quota"), convert=audit_second),
        ]
        with self.assertRaises(tomllib.FieldRuleConflictError) as exc_info:
            tomllib.loads(doc, field_rules=rules)
        exc = exc_info.exception
        self.assertEqual(exc.path, ("lots", 0, "quota"))
        self.assertEqual(exc.pos, doc.index("1.20"))
        self.assertEqual(len(exc.rules), 2)
        self.assertIn("position", str(exc))
        # Neither callback fired.
        self.assertEqual(audit_first.tokens, [])
        self.assertEqual(audit_second.tokens, [])

    def test_no_field_rules_keeps_parse_float_contract(self):
        doc = "a = 1.20\nb = 2\n"
        expected = {"a": Decimal("1.20"), "b": 2}
        self.assertEqual(tomllib.loads(doc, parse_float=Decimal), expected)
        self.assertEqual(
            tomllib.loads(doc, parse_float=Decimal, field_rules=[]), expected
        )
        self.assertEqual(tomllib.loads(doc), {"a": 1.2, "b": 2})

    def test_unselected_values_fall_back_to_parse_float(self):
        doc = "[[lots]]\nquota = 1.20\nmode = \"audit\"\n[[lots]]\nquota = 3.5\n"
        audit = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit,
                requires={"mode": "audit"},
            )
        ]
        result = tomllib.loads(
            doc, parse_float=lambda s: ("default", s), field_rules=rules
        )
        self.assertEqual(result["lots"][0]["quota"], Decimal("1.20"))
        self.assertEqual(result["lots"][1]["quota"], ("default", "3.5"))

    def test_token_positions_map_to_original_crlf_bytes(self):
        doc = "first = 1.5\r\nsecond = 2.25\r\n"
        audit = AuditLog()
        rules = [tomllib.FieldRule(path=("second",), convert=audit)]
        result = tomllib.loads(doc, field_rules=rules)
        self.assertEqual(result["second"], Decimal("2.25"))
        (token,) = audit.tokens
        self.assertIs(token.source, doc)
        self.assertEqual(token.pos, doc.index("2.25"))
        self.assertEqual(doc[token.pos : token.pos + 4], "2.25")

    def test_token_kinds(self):
        doc = "f = 1.0\ni = 7\nh = 0x1F\no = 0o17\nb = 0b11\n"
        audit = AuditLog(factory=str)
        rules = [
            tomllib.FieldRule(path=(key,), convert=audit)
            for key in ("f", "i", "h", "o", "b")
        ]
        tomllib.loads(doc, field_rules=rules)
        kinds = [token.kind for token in audit.tokens]
        self.assertEqual(kinds, ["float", "int", "hex_int", "oct_int", "bin_int"])

    def test_load_passes_field_rules_through(self):
        import io

        doc = b'[[lots]]\nquota = 1.20\nmode = "audit"\n'
        audit = AuditLog()
        rules = [
            tomllib.FieldRule(
                path=("lots", 0, "quota"),
                convert=audit,
                requires={"mode": "audit"},
            )
        ]
        result = tomllib.load(io.BytesIO(doc), field_rules=rules)
        self.assertEqual(result["lots"][0]["quota"], Decimal("1.20"))
        self.assertEqual(len(audit.tokens), 1)


if __name__ == "__main__":
    unittest.main()
