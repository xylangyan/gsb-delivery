"""对账引擎验收：全部断言基于真实 docopt 解析出的 ParsedOptions。"""

from __future__ import annotations

import pytest

from docopt import DocoptExit
from docopt import ParsedOptions
from reconcile import PositionState
from reconcile import ReadKind
from reconcile import ReadPosition
from reconcile.engine import parse_once
from reconcile.presets import old_version
from demo.ledger import build_archive_ledger
from demo.ledger import build_option_table_ledger
from demo.ledger import build_small_ledger
from demo.ledger import build_swap_ledger


def test_small_f_old_both_positions_are_f():
    ledger = build_small_ledger()
    receipt = ledger.batch_receipt("B001", "old")
    assert receipt.accepted
    assert isinstance(receipt.raw, ParsedOptions)
    assert receipt.intake_key == ("F", "F")
    assert receipt.state_vector == (PositionState.ACCEPTED, PositionState.ACCEPTED)


def test_small_f_new_attr_is_none_dict_key_still_f():
    ledger = build_small_ledger()
    receipt = ledger.batch_receipt("B001", "new")
    assert receipt.accepted
    assert receipt.raw is not None
    assert getattr(receipt.raw, "station_id") is None
    assert receipt.raw["<station_id>"] == "F"
    assert receipt.intake_key == (None, "F")
    assert receipt.state_vector == (PositionState.NONE_VALUE, PositionState.ACCEPTED)


def test_small_fg_rejected_by_old_accepted_by_new_as_g_f():
    ledger = build_small_ledger()
    old_receipt = ledger.batch_receipt("B002", "old")
    assert not old_receipt.accepted
    assert old_receipt.intake_key is None
    new_receipt = ledger.batch_receipt("B002", "new")
    assert new_receipt.accepted
    assert new_receipt.intake_key == ("G", "F")


def test_directed_transitions_small_ledger():
    ledger = build_small_ledger()
    transitions = ledger.directed_transitions("old", "new")
    labels = {(old, new): info["count"] for (old, new), info in transitions.items()}
    assert labels == {
        ("key=('F', 'F')", "key=(None, 'F')"): 1,
        ("key=('A', 'A')", "key=(None, 'A')"): 1,
        ("pending", "key=('G', 'F')"): 1,
    }
    pending_entry = transitions[("pending", "key=('G', 'F')")]
    assert pending_entry["first_batch_no"] == "B002"


def test_swap_produces_two_opposite_directions_not_one_total():
    ledger = build_swap_ledger()
    transitions = ledger.directed_transitions("pick-x", "pick-y")
    assert len(transitions) == 2
    k1 = transitions[("key=('K1',)", "key=('K2',)")]
    k2 = transitions[("key=('K2',)", "key=('K1',)")]
    assert k1["count"] == 1 and k1["first_batch_no"] == "B101"
    assert k2["count"] == 1 and k2["first_batch_no"] == "B102"


def test_three_states_are_distinguished():
    ledger = build_archive_ledger()
    v3 = ledger.batch_receipt("B203", "hub-v3")
    states = {read.position.key: read.state for read in v3.reads}
    assert states["<node>"] is PositionState.MISSING
    v4 = ledger.batch_receipt("B206", "hub-v4")
    none_reads = {
        r.position.key: r
        for r in v4.reads
        if r.state is PositionState.NONE_VALUE
    }
    assert set(none_reads) == {"station_id", "<station_id>"}
    assert all(r.value is None for r in none_reads.values())
    missing_reads = [r for r in v4.reads if r.state is PositionState.MISSING]
    assert missing_reads == []


def test_dict_missing_means_absent_key_not_none_value():
    ledger = build_archive_ledger()
    receipt = ledger.batch_receipt("B203", "hub-v3")
    node_read = next(r for r in receipt.reads if r.position.key == "<node>")
    assert node_read.position.kind is ReadKind.DICT
    assert node_read.state is PositionState.MISSING
    assert "<node>" not in receipt.raw


def test_value_types_and_list_order_preserved():
    ledger = build_archive_ledger()
    receipt = ledger.batch_receipt("B204", "hub-v4")
    tag_read = next(r for r in receipt.reads if r.position.key == "--tag")
    assert tag_read.value == ["a", "b"]
    assert isinstance(tag_read.value, list)
    assert isinstance(receipt.raw["purge"], bool)


def test_parse_calls_bounded_by_templates_not_batches():
    ledger = build_archive_ledger()
    ledger.directed_transitions("hub-v3", "hub-v4")
    assert ledger.parse_calls == 8
    ledger.explain_batch("B201")
    ledger.explain_batch("B202")
    ledger.explain_batch("B205")
    assert len(ledger.batches) == 6
    assert len(ledger.templates) == 4
    assert ledger.parse_calls <= len(ledger.templates) * len(ledger.versions)
    assert ledger.parse_calls < len(ledger.batches) * len(ledger.versions)


def test_withdrawn_manifest_keeps_old_receipts_queryable():
    ledger = build_archive_ledger()
    before = ledger.batch_receipt("B201", "hub-v4")
    ledger.withdraw_manifest("hub-v4")
    after = ledger.batch_receipt("B201", "hub-v4")
    assert ledger.versions["hub-v4"].withdrawn
    assert after.intake_key == before.intake_key == (None, "F", [], None)


def test_identical_scheme_and_positions_reuses_receipt_without_parsing():
    ledger = build_archive_ledger()
    for template_id in ledger.templates:
        ledger.receipt_for("hub-v4r", template_id)
        ledger.receipt_for("hub-v4c", template_id)
    before = ledger.parse_calls
    report = ledger.affected_templates("hub-v4r", "hub-v4c")
    assert ledger.parse_calls == before
    assert len(report["reused_receipts"]) == 4
    assert report["rechecked_templates"] == []


def test_explicitly_replaced_template_is_rechecked_even_if_scheme_same():
    ledger = build_small_ledger()
    for template_id in ledger.templates:
        ledger.receipt_for("old", template_id)
    before = ledger.parse_calls
    report = ledger.affected_templates("old", "old", explicitly_replaced={"T-F"})
    assert report["reused_receipts"] == ["T-FG", "T-A"]
    assert [item["template_id"] for item in report["rechecked_templates"]] == ["T-F"]
    assert ledger.parse_calls == before


def test_same_argv_different_option_tables_yield_different_real_values():
    ledger = build_option_table_ledger()
    with_default = ledger.batch_receipt("B301", "opt-default")
    no_default = ledger.batch_receipt("B301", "opt-nodefault")
    assert with_default.intake_key == ("D", "D")
    assert no_default.intake_key == (None, None)
    assert no_default.state_vector == (
        PositionState.NONE_VALUE,
        PositionState.NONE_VALUE,
    )


def test_default_help_disabled_does_not_exit():
    from reconcile import ParseScheme

    scheme = ParseScheme(
        usage="Usage:\n    intake <station_id> [--help]\n",
        options_table="Options:\n    --help  Show help.\n",
        options_first=False,
    )
    accepted, parsed, error = parse_once(scheme, ("F", "--help"))
    assert accepted and error is None
    assert isinstance(parsed, ParsedOptions)
    assert parsed["--help"] is True


def test_rejection_is_docopt_exit_not_handwritten_rule():
    scheme = old_version().scheme
    accepted, parsed, error = parse_once(scheme, ("F", "--station-id=G"))
    assert not accepted and parsed is None
    assert "unmatched" in error


def test_explain_batch_reports_value_provenance():
    ledger = build_small_ledger()
    report = ledger.explain_batch("B001")
    new_info = report["versions"]["new"]
    provenance = {read["position"]: read["state"] for read in new_info["reads"]}
    assert provenance == {".station_id": "none", "['<station_id>']": "accepted"}


def test_options_first_flag_is_passed_through():
    from reconcile import CodeVersion
    from reconcile import ParseScheme
    from reconcile import ReadManifest

    usage = "Usage:\n    intake <station_id> [--station-id=<src>]\n"
    table = "Options:\n    --station-id=<src>  Src\n"
    interspersed = ("F", "--station-id=G")
    strict = CodeVersion(
        "strict",
        ParseScheme(usage, table, True),
        ReadManifest("m", "strict", (ReadPosition.dict("<station_id>"),)),
    )
    relaxed = CodeVersion(
        "relaxed",
        ParseScheme(usage, table, False),
        ReadManifest("m", "relaxed", (ReadPosition.dict("<station_id>"),)),
    )
    strict_ok, _, strict_err = parse_once(strict.scheme, interspersed)
    relaxed_ok, relaxed_parsed, _ = parse_once(relaxed.scheme, interspersed)
    assert not strict_ok and strict_err
    assert relaxed_ok and relaxed_parsed["--station-id"] == "G"


def test_docopt_exit_is_the_library_exception():
    with pytest.raises(DocoptExit):
        from docopt import docopt

        docopt(
            old_version().scheme.docstring,
            argv=["F", "--station-id=G"],
            default_help=False,
        )
