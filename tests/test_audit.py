import unittest

import cantools
from cantools.database.can import (
    BitReading,
    DifferenceReading,
    Message,
    PayloadAudit,
    Report,
    Signal,
    SignalReading,
)
from cantools.database.errors import AuditError

MUX_DBC = '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 100 Frame: 4 ECU
 SG_ Mode M : 0|1@1+ (1,0) [0|1] "" ECU
 SG_ X0 m0 : 15|8@0- (0.25,0) [0|0] "" ECU
 SG_ X1 m1 : 8|8@1+ (0.125,0) [0|0] "" ECU
 SG_ Y : 16|8@1+ (0.25,0) [0|0] "" ECU
 SG_ Z : 24|8@1+ (0.25,0) [0|0] "" ECU
'''

X_MAP = {0: "X0", 1: "X1"}


def build_audit(extra_reports=None):
    database = cantools.database.load_string(
        MUX_DBC, database_format="dbc", strict=False
    )
    message = database.get_message_by_name("Frame")
    known = dict.fromkeys(range(7), 0)
    reports = [
        Report(
            "A",
            SignalReading(None, 1.00, 1.25, signal_map=X_MAP),
            SignalReading("Y", 1.00, 1.25),
            SignalReading("Z", 1.00, 1.25),
        ),
        Report(
            "R1",
            DifferenceReading(None, "Y", 0.10, 0.25, first_map=X_MAP),
        ),
        Report("R2", DifferenceReading("Y", "Z", 0.10, 0.25)),
        Report(
            "R3",
            DifferenceReading("Z", None, 0.10, 0.25, second_map=X_MAP),
        ),
    ]
    if extra_reports:
        reports.extend(extra_reports)
    return PayloadAudit(message, known, reports)


class TestPayloadAuditNarrative(unittest.TestCase):
    def test_reports_narrow_down_to_mode_one(self):
        audit = build_audit()
        mode_one = (("Mode", 1),)

        self.assertEqual(audit.feasible_selectors(), [mode_one])
        self.assertEqual(audit.column(mode_one, "X1"), (9,))
        self.assertEqual(audit.column(mode_one, "Y"), (4, 5))
        self.assertEqual(audit.column(mode_one, "Z"), (4, 5))

        self.assertTrue(audit.verify(bytes.fromhex("01090405")))
        self.assertTrue(audit.verify(bytes.fromhex("01090504")))
        self.assertFalse(audit.verify(bytes.fromhex("01090404")))

        witness = audit.witness(mode_one)
        self.assertEqual(len(witness), 4)
        self.assertTrue(audit.verify(witness))
        self.assertEqual(witness[0], 0x01)
        self.assertEqual(witness[1], 0x09)
        self.assertIn(witness[2:], (b"\x04\x05", b"\x05\x04"))

    def test_mode_zero_path_is_ineligible_without_required_signal(self):
        audit = build_audit()
        mode_zero = (("Mode", 0),)
        self.assertNotIn(mode_zero, audit.feasible_selectors())
        with self.assertRaises(AuditError):
            audit.witness(mode_zero)

    def test_minimal_unsat_core_and_report_withdrawal(self):
        report_m = Report("M", BitReading(15, 0))
        all_reports = build_audit([report_m]).reports
        audit = build_audit([report_m])

        self.assertFalse(audit.is_feasible())
        self.assertEqual(audit.unsat_core(), ("R1", "R2", "R3", "M"))

        # The core is inclusion-minimal: dropping any single report
        # leaves a feasible system.
        for report_id in ("R1", "R2", "R3", "M"):
            trial = PayloadAudit(
                audit.message,
                dict.fromkeys(range(7), 0),
                [
                    report
                    for report in all_reports
                    if report.report_id != report_id
                ],
            )
            self.assertTrue(
                trial.is_feasible(),
                f"removing {report_id} should restore feasibility",
            )

        # Withdraw R1 for good: both modes return and equal Y/Z codes
        # remain incompatible.
        audit.remove_report("R1")
        self.assertEqual(
            audit.feasible_selectors(),
            [(("Mode", 0),), (("Mode", 1),)],
        )
        self.assertTrue(audit.verify(bytes.fromhex("00040405")))
        self.assertTrue(audit.verify(bytes.fromhex("01080405")))
        self.assertFalse(audit.verify(bytes.fromhex("00040404")))

        self.assertEqual(
            audit.witness((("Mode", 0),)), bytes.fromhex("00040405")
        )
        self.assertEqual(
            audit.witness((("Mode", 1),)), bytes.fromhex("01080405")
        )
        self.assertIsNone(audit.unsat_core())


class TestPayloadAuditMechanics(unittest.TestCase):
    def setUp(self):
        database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 200 Plain: 2 ECU
 SG_ Level : 0|8@1+ (0.5,2) [0|0] "" ECU
 SG_ Flag : 8|1@1+ (1,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        self.message = database.get_message_by_name("Plain")

    def test_interval_uses_scale_and_offset(self):
        # raw 2 -> 3.0, raw 3 -> 3.5, raw 4 -> 4.0
        audit = PayloadAudit(
            self.message,
            reports=[Report("r", SignalReading("Level", 3.0, 4.0))],
        )
        self.assertEqual(audit.column((), "Level"), (2, 3, 4))
        witness = audit.witness(())
        self.assertTrue(audit.verify(witness))

    def test_multiple_reports_on_one_signal_intersect(self):
        audit = PayloadAudit(
            self.message,
            reports=[
                Report("a", SignalReading("Level", 1.0, 3.0)),
                Report("b", SignalReading("Level", 2.5, 4.0)),
            ],
        )
        # raw 0 -> 2.0, raw 1 -> 2.5, raw 2 -> 3.0; the intersection
        # [2.5, 3.0] leaves raw 1 and 2 only.
        self.assertEqual(audit.column((), "Level"), (1, 2))
        witness = audit.witness(())
        self.assertTrue(audit.verify(witness))
        # A value satisfying only one report must not verify.
        self.assertFalse(audit.verify(bytes([0x00, 0x00])))

    def test_known_bits_are_honored(self):
        audit = PayloadAudit(
            self.message,
            known_bits={15: 1},
            reports=[Report("r", SignalReading("Level", 3.0, 4.0))],
        )
        witness = audit.witness(())
        self.assertEqual(witness[1] & 0x01, 1)
        self.assertTrue(audit.verify(witness))

        # A frame violating a known bit cannot verify.
        tampered = bytes([witness[0], witness[1] & 0xFE])
        self.assertFalse(audit.verify(tampered))

    def test_verify_rejects_wrong_length(self):
        audit = PayloadAudit(self.message)
        self.assertFalse(audit.verify(b"\x00"))

    def test_bit_reading_report_toggles_feasibility(self):
        database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 204 Bits: 1 ECU
 SG_ Level : 0|8@1+ (1,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        message = database.get_message_by_name("Bits")
        audit = PayloadAudit(
            message,
            reports=[
                Report("r", SignalReading("Level", 0, 0)),
                Report("bit", BitReading(0, 1)),
            ],
        )
        # raw 0 conflicts with the most significant bit forced to 1.
        self.assertFalse(audit.is_feasible())
        audit.remove_report("bit")
        self.assertTrue(audit.is_feasible())

    def test_column_drops_codes_that_cannot_satisfy_full_frame(self):
        database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 201 Pair: 2 ECU
 SG_ A : 0|8@1+ (1,0) [0|0] "" ECU
 SG_ B : 8|8@1+ (1,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        message = database.get_message_by_name("Pair")
        audit = PayloadAudit(
            message,
            reports=[
                Report("single", SignalReading("A", 0, 5)),
                Report("diff", DifferenceReading("A", "B", 1, 1)),
            ],
        )
        # A=0 would need B=255 (abs difference 1), which is allowed,
        # but A=5 would need B=4 or 6 -- both available. A itself never
        # reaches 6..255 due to the single reading.
        self.assertEqual(audit.column((), "A"), (0, 1, 2, 3, 4, 5))
        # A=6 passes the difference math in isolation but violates the
        # single-reading interval, so it must not appear.
        self.assertNotIn(6, audit.column((), "A"))
        self.assertTrue(audit.verify(audit.witness(())))

    def test_signed_big_endian_signal(self):
        database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 202 Signed: 1 ECU
 SG_ Temp : 7|8@0- (0.5,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        message = database.get_message_by_name("Signed")
        audit = PayloadAudit(
            message,
            reports=[Report("r", SignalReading("Temp", -1.5, -0.5))],
        )
        # raw -3, -2, -1 are stored as 253, 254, 255.
        self.assertEqual(audit.column((), "Temp"), (253, 254, 255))
        witness = audit.witness(())
        decoded = message.decode(witness)
        self.assertIn(decoded["Temp"], (-1.5, -1.0, -0.5))

    def test_can_fd_64_bytes_without_enumerating_payloads(self):
        signals = "\n".join(
            f' SG_ S{index} : {8 * index}|8@1+ (1,0) [0|0] "" ECU'
            for index in range(64)
        )
        database = cantools.database.load_string(
            f'''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 203 Big: 64 ECU
{signals}
''',
            database_format="dbc",
        )
        message = database.get_message_by_name("Big")
        self.assertEqual(message.length, 64)
        audit = PayloadAudit(
            message,
            reports=[
                Report("head", SignalReading("S0", 7, 7)),
                Report("tail", SignalReading("S63", 9, 9)),
                Report(
                    "gap", DifferenceReading("S0", "S63", 2, 2)
                ),
            ],
        )
        witness = audit.witness(())
        self.assertEqual(len(witness), 64)
        self.assertEqual(witness[0], 7)
        self.assertEqual(witness[63], 9)
        self.assertTrue(audit.verify(witness))
        self.assertEqual(audit.column((), "S63"), (9,))
        self.assertFalse(audit.verify(bytes(64)))


class TestPayloadAuditErrors(unittest.TestCase):
    def setUp(self):
        self.database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 300 Msg: 2 ECU
 SG_ Level : 0|8@1+ (1,0) [0|0] "" ECU
 SG_ Other : 8|8@1+ (1,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        self.message = self.database.get_message_by_name("Msg")

    def test_float_signal_is_rejected(self):
        float_database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 301 FloatMsg: 4 ECU
 SG_ Value : 0|32@1+ (1,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        float_message = float_database.get_message_by_name("FloatMsg")
        float_message.get_signal_by_name("Value").conversion.is_float = True
        with self.assertRaises(AuditError):
            PayloadAudit(
                float_message,
                reports=[Report("r", SignalReading("Value", 0, 1))],
            )

    def test_unknown_signal_and_map_target(self):
        with self.assertRaises(AuditError):
            PayloadAudit(
                self.message,
                reports=[Report("r", SignalReading("Nope", 0, 1))],
            )
        with self.assertRaises(AuditError):
            PayloadAudit(
                self.message,
                reports=[
                    Report(
                        "r",
                        SignalReading(
                            None, 0, 1, signal_map={0: "Nope"}
                        ),
                    )
                ],
            )

    def test_bad_known_bit(self):
        with self.assertRaises(AuditError):
            PayloadAudit(self.message, known_bits={16: 0})
        with self.assertRaises(AuditError):
            PayloadAudit(self.message, known_bits={0: 2})

    def test_bad_report_shapes(self):
        with self.assertRaises(AuditError):
            PayloadAudit(self.message, reports=[Report("empty")])
        with self.assertRaises(AuditError):
            PayloadAudit(
                self.message,
                reports=[
                    Report("r", SignalReading("Level", 2, 1)),
                ],
            )
        with self.assertRaises(AuditError):
            PayloadAudit(
                self.message,
                reports=[
                    Report(
                        "r",
                        DifferenceReading("Level", "Other", -1, 1),
                    )
                ],
            )
        with self.assertRaises(AuditError):
            PayloadAudit(
                self.message,
                reports=[Report("r", BitReading(99, 0))],
            )

    def test_duplicate_report_id_and_missing_removal(self):
        reports = [
            Report("r", SignalReading("Level", 0, 1)),
            Report("r", SignalReading("Other", 0, 1)),
        ]
        with self.assertRaises(AuditError):
            PayloadAudit(self.message, reports=reports)

        audit = PayloadAudit(
            self.message,
            reports=[Report("r", SignalReading("Level", 0, 1))],
        )
        with self.assertRaises(AuditError):
            audit.remove_report("missing")

    def test_witness_for_infeasible_path(self):
        audit = PayloadAudit(
            self.message,
            reports=[
                Report("a", SignalReading("Level", 0, 0)),
                Report("b", BitReading(0, 1)),
            ],
        )
        self.assertFalse(audit.is_feasible())
        with self.assertRaises(AuditError):
            audit.witness(())

    def test_unknown_path(self):
        audit = PayloadAudit(self.message)
        with self.assertRaises(AuditError):
            audit.column((("Mode", 1),), "Level")


class TestPayloadAuditLayout(unittest.TestCase):
    def nested_message(self):
        mux_one = Signal(
            "M1", start=0, length=4, is_multiplexer=True
        )
        mux_two = Signal(
            "M2",
            start=4,
            length=4,
            is_multiplexer=True,
            multiplexer_ids=[0],
            multiplexer_signal="M1",
        )
        signal_a = Signal(
            "A",
            start=8,
            length=8,
            multiplexer_ids=[0],
            multiplexer_signal="M2",
        )
        signal_b = Signal(
            "B",
            start=8,
            length=8,
            multiplexer_ids=[1],
            multiplexer_signal="M2",
        )
        signal_c = Signal(
            "C",
            start=16,
            length=8,
            multiplexer_ids=[1],
            multiplexer_signal="M1",
        )
        return Message(
            frame_id=1,
            name="Nested",
            length=3,
            signals=[mux_one, mux_two, signal_a, signal_b, signal_c],
            strict=False,
        )

    def test_nested_multiplexer_paths(self):
        audit = PayloadAudit(self.nested_message())
        self.assertEqual(
            [path.selectors for path in audit.paths],
            [
                (("M1", 0), ("M2", 0)),
                (("M1", 0), ("M2", 1)),
                (("M1", 1),),
            ],
        )

        reading = Report(
            "r",
            SignalReading(None, 3, 3, signal_map={0: "A", 1: "B"}),
        )
        constrained = PayloadAudit(self.nested_message(), reports=[reading])
        self.assertEqual(
            [path.selectors for path in constrained.feasible_paths()],
            [(("M1", 0), ("M2", 0)), (("M1", 0), ("M2", 1))],
        )
        path_zero = (("M1", 0), ("M2", 0))
        self.assertEqual(constrained.column(path_zero, "A"), (3,))
        self.assertEqual(
            constrained.witness(path_zero), bytes.fromhex("000300")
        )
        with self.assertRaises(AuditError):
            constrained.witness((("M1", 1),))

    def test_witness_agrees_with_library_encode_decode(self):
        database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 400 Layout: 4 ECU
 SG_ CrossLE : 4|12@1+ (0.25,1) [0|0] "" ECU
 SG_ CrossBE : 23|12@0+ (0.5,-2) [0|0] "" ECU
''',
            database_format="dbc",
        )
        message = database.get_message_by_name("Layout")
        audit = PayloadAudit(
            message,
            reports=[
                Report(
                    "r",
                    SignalReading("CrossLE", 1.5, 2.0),
                    SignalReading("CrossBE", 10.0, 12.0),
                ),
            ],
        )
        witness = audit.witness(())
        decoded = message.decode(witness, decode_choices=False)
        self.assertIn(decoded["CrossLE"], (1.5, 1.75, 2.0))
        self.assertIn(decoded["CrossBE"], (10.0, 10.5, 11.0, 11.5, 12.0))
        self.assertEqual(
            message.encode(decoded, strict=False), witness
        )

    def test_column_domain_limit(self):
        database = cantools.database.load_string(
            '''VERSION ""
NS_ :
BS_:
BU_: ECU
BO_ 401 Wide: 4 ECU
 SG_ Wide : 0|32@1+ (1,0) [0|0] "" ECU
''',
            database_format="dbc",
        )
        message = database.get_message_by_name("Wide")
        audit = PayloadAudit(message)
        with self.assertRaises(AuditError):
            audit.column((), "Wide")

    def test_signal_extending_beyond_message_is_rejected(self):
        message = Message(
            frame_id=2,
            name="Short",
            length=1,
            signals=[Signal("Tail", start=4, length=8)],
            strict=False,
        )
        with self.assertRaises(AuditError):
            PayloadAudit(message)


if __name__ == "__main__":
    unittest.main()
