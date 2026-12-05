# Copyright 2026 PyUSB contributors
#
# Tests for usb.labelplan: per-connection read-name planning with the
# simulated descriptor backend.  These tests need no USB hardware and no
# native libusb backend.

import array
import json

import pytest

import usb.core as usb_core
import usb.util as usb_util

from usb import labelplan as lp


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def make_connection(connection_id, bus=1, port_path=(2,), address=5,
                    model="GSB-USB-X1", vendor_id=0x1234, product_id=0x5678):
    return lp.ConnectionRef(
        connection_id=connection_id, bus=bus, port_path=tuple(port_path),
        address=address, model=model, vendor_id=vendor_id, product_id=product_id,
    )


def make_sheet(connection_id, language_order, labels, **connection_kwargs):
    return lp.ReadSheet(
        connection=make_connection(connection_id, **connection_kwargs),
        language_order=tuple(language_order),
        labels=tuple(labels),
    )


def make_window(sheets, budget=10, allowlist=None, name="test-window"):
    return lp.CollectionWindow(
        sheets=tuple(sheets),
        budget=budget,
        allowlist=allowlist or lp.DescriptorAllowlist(),
        name=name,
    )


def make_backend(models):
    return lp.SimulatedDescriptorBackend({
        model.connection.connection_id: model for model in models
    })


def product_label(index=2, name="product"):
    return lp.LabelSpec(name=name, descriptor_index=index)


def serial_label(index=0, name="serial"):
    return lp.LabelSpec(name=name, descriptor_index=index)


def row(report, connection_id, label_name="product"):
    for candidate in report.rows:
        if (candidate.connection.connection_id == connection_id
                and candidate.label.name == label_name):
            return candidate
    raise KeyError((connection_id, label_name))


# ---------------------------------------------------------------------------
# Codec parity with the shipped pyusb "original library" semantics
# ---------------------------------------------------------------------------


class FakePyUSBDevice:
    """Minimal Device stand-in recording ctrl_transfer calls."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def ctrl_transfer(self, bmRequestType, bRequest, wValue=0, wIndex=0,
                      data_or_wLength=None, timeout=None):
        index = wValue & 0xFF
        self.calls.append((bmRequestType, bRequest, wValue, wIndex, data_or_wLength))
        response = self.responses[(index, wIndex)]
        if isinstance(response, Exception):
            raise response
        return array.array("B", bytes(response))


def test_codec_matches_pyusb_util_and_index_zero_makes_no_traffic():
    table = lp.build_language_table_buffer((lp.LANG_EN_US, lp.LANG_JA_JP))
    name_b2 = lp.build_string_descriptor_buffer("B2")
    empty = lp.build_string_descriptor_buffer("")
    device = FakePyUSBDevice({
        (0, 0): table,
        (2, lp.LANG_JA_JP): name_b2,
        (3, lp.LANG_EN_US): empty,
    })

    assert usb_util.get_langids(device) == (0x0409, 0x0411)
    assert lp.decode_langids(bytes(table)) == (0x0409, 0x0411)
    assert usb_util.get_string(device, 2, lp.LANG_JA_JP) == "B2"
    assert lp.decode_string(bytes(name_b2)) == "B2"
    assert usb_util.get_string(device, 3, lp.LANG_EN_US) == ""
    assert lp.decode_string(bytes(empty)) == ""

    calls_before_index_zero = len(device.calls)
    assert usb_util.get_string(device, 0) is None
    assert len(device.calls) == calls_before_index_zero
    assert any(call[2] == 0x0300 and call[3] == 0 for call in device.calls)
    assert any(call[2] == 0x0302 and call[3] == lp.LANG_JA_JP for call in device.calls)


# ---------------------------------------------------------------------------
# Index 0 rule and zero budget
# ---------------------------------------------------------------------------


def test_index_zero_is_unnamed_without_request_even_at_zero_budget():
    sheet = make_sheet("C1", [lp.LANG_EN_US], [serial_label(0)])
    window = make_window([sheet], budget=0)
    plan = lp.build_plan(window)

    report = lp.run_plan(plan, make_backend([]))

    assert report.requests_used == 0
    assert report.records == ()
    assert row(report, "C1", "serial").verdict.status is lp.Outcome.UNNAMED
    assert row(report, "C1", "serial").ledger_status is lp.Outcome.UNNAMED
    assert report.settled_required() == 1
    assert report.named_required() == 0


# ---------------------------------------------------------------------------
# The worked example from the task statement
# ---------------------------------------------------------------------------


def test_canonical_example_reproduces_story_and_preserves_identity():
    window = lp.canonical_window()
    scenarios = lp.canonical_scenarios()
    vouchers = lp.canonical_voucher()
    recommendation = lp.choose_recommended_plan(window, scenarios, vouchers=vouchers)
    plan = recommendation.plan

    assert plan.config.language_max_attempts == 2

    canonical = scenarios[0]
    assert canonical.name == "canonical-retry"
    report = lp.run_plan(plan, canonical.backend(),
                         scenario_name=canonical.name, vouchers=vouchers)

    assert report.requests_used == 5
    assert report.budget <= window.budget

    request_keys = [
        (record.request.key.connection_id,
         record.request.key.index,
         record.request.key.langid,
         record.attempt)
        for record in report.records
    ]
    assert request_keys == [
        ("C1", 0, 0, 1),
        ("C1", 2, lp.LANG_EN_US, 1),
        ("C2", 0, 0, 1),
        ("C2", 0, 0, 2),
        ("C2", 2, lp.LANG_JA_JP, 1),
    ]

    assert report.records[2].outcome is lp.Outcome.REJECTED
    assert "拒绝" in report.records[2].summary
    assert report.records[3].outcome is lp.Outcome.READ
    assert report.records[3].decoded == (lp.LANG_JA_JP, lp.LANG_EN_US)

    c1_product = row(report, "C1", "product")
    assert c1_product.verdict.status is lp.Outcome.READ
    assert c1_product.verdict.value == "A"
    assert c1_product.verdict.langid == lp.LANG_EN_US
    assert c1_product.evidence_connection_id == "C1"

    c2_product = row(report, "C2", "product")
    assert c2_product.verdict.status is lp.Outcome.READ
    assert c2_product.verdict.value == "B2"
    assert c2_product.verdict.langid == lp.LANG_JA_JP
    assert c2_product.evidence_connection_id == "C2"
    assert c2_product.verdict.value not in ("A", "B")

    assert row(report, "C1", "serial").verdict.status is lp.Outcome.UNNAMED
    assert row(report, "C2", "serial").verdict.status is lp.Outcome.UNNAMED
    assert all(record.request.key.connection_id in ("C1", "C2")
               for record in report.records)

    payload = plan.to_dict()
    assert json.dumps(payload, ensure_ascii=False)
    rendered = plan.render()
    assert "wValue=0x0302" in rendered
    assert "0x0411" in rendered and "0x0409" in rendered
    assert report.to_dict()["rows"]


def test_prediction_report_worst_case_and_four_distinct_outcomes():
    window = lp.canonical_window()
    scenarios = lp.canonical_scenarios()
    vouchers = lp.canonical_voucher()
    plan = lp.build_plan(window, lp.PolicyConfig(language_max_attempts=2))

    prediction = lp.evaluate_prediction(plan, scenarios, vouchers=vouchers)

    assert prediction.budget_feasible
    assert prediction.worst_settled_required == 3
    assert prediction.worst_named_required == 1
    assert prediction.worst_requests == 5

    by_name = {outcome.scenario.name: outcome for outcome in prediction.outcomes}
    assert by_name["canonical-retry"].settled_required == 4
    assert by_name["smooth-default"].settled_required == 4

    hard = by_name["hard-reject"].report
    c2_hard = row(hard, "C2", "product")
    assert c2_hard.verdict.status is lp.Outcome.REJECTED
    assert c2_hard.ledger_status is lp.Outcome.MISSING_EVIDENCE
    assert c2_hard.handoff is not None
    assert c2_hard.handoff.voucher.voucher_id == "VOUCHER-20261205-C1-HANDOFF"
    assert c2_hard.displayed_value == "A"
    assert c2_hard.displayed_language == lp.LANG_EN_US
    assert c2_hard.evidence_connection_id == "C1"
    assert c2_hard.verdict.value is None
    assert hard.status_counts()["missing_evidence"] == 1
    assert "rejected" not in hard.status_counts()

    no_lang = by_name["device-no-language"].report
    c2_no_lang = row(no_lang, "C2", "product")
    assert c2_no_lang.verdict.status is lp.Outcome.NO_LANGUAGE
    assert c2_no_lang.ledger_status is lp.Outcome.NO_LANGUAGE
    assert no_lang.status_counts()["no_language"] == 1
    assert "missing_evidence" not in no_lang.status_counts()

    text = prediction.render()
    assert "最不利回执下仍可确认必交标签: 3 个" in text


def test_scenario_receipts_are_paired_and_never_mixed():
    def world(c2_text):
        c1 = lp.DescriptorModel(
            connection=make_connection("C1"),
            language_table=lp.RawReceipt(
                lp.build_language_table_buffer((lp.LANG_EN_US, lp.LANG_JA_JP))),
            strings={(2, lp.LANG_EN_US): lp.TextReceipt("A")},
        )
        c2 = lp.DescriptorModel(
            connection=make_connection("C2"),
            language_table=lp.RawReceipt(
                lp.build_language_table_buffer((lp.LANG_JA_JP, lp.LANG_EN_US))),
            strings={(2, lp.LANG_JA_JP): lp.TextReceipt(c2_text)},
        )
        return [c1, c2]

    window = lp.canonical_window(budget=8)
    plan = lp.build_plan(window)
    scenarios = [
        lp.make_scenario("set-alpha", world("ALPHA")),
        lp.make_scenario("set-beta", world("BETA")),
    ]
    prediction = lp.evaluate_prediction(plan, scenarios)
    values = {
        outcome.scenario.name: row(outcome.report, "C2", "product").verdict.value
        for outcome in prediction.outcomes
    }
    assert values == {"set-alpha": "ALPHA", "set-beta": "BETA"}


# ---------------------------------------------------------------------------
# Adaptive language walk and the empty-string distinction
# ---------------------------------------------------------------------------


def test_policy_walks_approved_languages_until_first_readable():
    sheet = make_sheet("C1", [lp.LANG_EN_US, lp.LANG_JA_JP], [product_label(2)])
    window = make_window([sheet], budget=6)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(
            lp.build_language_table_buffer((lp.LANG_EN_US, lp.LANG_JA_JP))),
        strings={
            (2, lp.LANG_EN_US): lp.RejectionReceipt("en string stalled", code=-9),
            (2, lp.LANG_JA_JP): lp.TextReceipt("第二语言产品名"),
        },
    )
    report = lp.run_plan(lp.build_plan(window), make_backend([model]))

    string_records = [r for r in report.records if r.role == "string_read"]
    assert [(r.request.key.langid, r.outcome) for r in string_records] == [
        (lp.LANG_EN_US, lp.Outcome.REJECTED),
        (lp.LANG_JA_JP, lp.Outcome.READ),
    ]
    verdict = row(report, "C1").verdict
    assert verdict.status is lp.Outcome.READ
    assert verdict.value == "第二语言产品名"
    assert verdict.langid == lp.LANG_JA_JP
    assert report.requests_used == 3


def test_read_back_empty_string_is_distinct_and_stops_chain():
    sheet = make_sheet("C1", [lp.LANG_EN_US, lp.LANG_JA_JP], [product_label(2)])
    window = make_window([sheet], budget=6)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(
            lp.build_language_table_buffer((lp.LANG_EN_US, lp.LANG_JA_JP))),
        strings={(2, lp.LANG_EN_US): lp.TextReceipt("")},
    )
    report = lp.run_plan(lp.build_plan(window), make_backend([model]))

    verdict = row(report, "C1").verdict
    assert verdict.status is lp.Outcome.EMPTY
    assert verdict.value == ""
    assert verdict.langid == lp.LANG_EN_US
    assert report.settled_required() == 1
    assert report.named_required() == 0
    assert sum(1 for r in report.records if r.role == "string_read") == 1


def test_empty_language_table_is_no_language_not_rejection():
    sheet = make_sheet("C1", [lp.LANG_EN_US], [product_label(2), serial_label(0)])
    window = make_window([sheet], budget=5)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer(())),
    )
    report = lp.run_plan(lp.build_plan(window), make_backend([model]))

    assert report.requests_used == 1
    assert row(report, "C1", "product").verdict.status is lp.Outcome.NO_LANGUAGE
    assert row(report, "C1", "serial").verdict.status is lp.Outcome.UNNAMED
    assert report.status_counts() == {"no_language": 1, "unnamed": 1}


def test_persistent_language_rejection_is_rejected_after_retry_budget():
    sheet = make_sheet("C1", [lp.LANG_EN_US], [product_label(2)])
    window = make_window([sheet], budget=5)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=(
            lp.RejectionReceipt("stall 1", code=-9),
            lp.RejectionReceipt("stall 2", code=-9),
        ),
    )
    plan = lp.build_plan(window, lp.PolicyConfig(language_max_attempts=2))
    report = lp.run_plan(plan, make_backend([model]))

    lang_records = [r for r in report.records if r.role == "language_table"]
    assert len(lang_records) == 2
    assert all(r.outcome is lp.Outcome.REJECTED for r in lang_records)
    assert row(report, "C1").verdict.status is lp.Outcome.REJECTED
    assert report.status_counts() == {"rejected": 1}


# ---------------------------------------------------------------------------
# Request cap
# ---------------------------------------------------------------------------


def test_plan_never_exceeds_request_cap_and_marks_remaining_budget_stopped():
    window = lp.canonical_window(budget=3)
    plan = lp.build_plan(window)
    canonical = lp.canonical_scenarios()[0]
    backend = canonical.backend()

    report = lp.run_plan(plan, backend, vouchers=lp.canonical_voucher())

    assert report.requests_used == 3
    assert len(backend.raw_log) == 3
    assert report.budget_exhausted is True
    assert [r.seq for r in report.records] == [1, 2, 3]
    assert row(report, "C1", "product").verdict.status is lp.Outcome.READ
    assert row(report, "C2", "product").verdict.status is lp.Outcome.BUDGET_STOPPED
    assert row(report, "C1", "serial").verdict.status is lp.Outcome.UNNAMED
    assert row(report, "C2", "serial").verdict.status is lp.Outcome.UNNAMED


def test_zero_budget_resolves_only_free_unnamed_labels():
    window = lp.canonical_window(budget=0)
    report = lp.run_plan(lp.build_plan(window), lp.SimulatedDescriptorBackend())
    assert report.requests_used == 0
    assert all(
        row.verdict.status is lp.Outcome.UNNAMED
        for row in report.rows if row.label.descriptor_index == 0
    )
    assert all(
        row.verdict.status is lp.Outcome.BUDGET_STOPPED
        for row in report.rows if row.label.descriptor_index != 0
    )


# ---------------------------------------------------------------------------
# Descriptor allowlist
# ---------------------------------------------------------------------------


def test_allowlist_blocks_unlisted_string_index_without_request():
    sheet = make_sheet("C1", [lp.LANG_EN_US], [product_label(2), product_label(7, name="extra")])
    allowlist = lp.DescriptorAllowlist(string_indices=frozenset({2}))
    window = make_window([sheet], budget=6, allowlist=allowlist)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
        strings={(2, lp.LANG_EN_US): lp.TextReceipt("Allowed")},
    )
    backend = make_backend([model])
    report = lp.run_plan(lp.build_plan(window), backend)

    assert row(report, "C1", "product").verdict.value == "Allowed"
    extra = row(report, "C1", "extra")
    assert extra.verdict.status is lp.Outcome.NOT_ALLOWED
    assert not any(r.request.key.index == 7 for r in report.records)
    assert all(req.key.index != 7 for req, _ in backend.raw_log)


def test_language_table_allowlist_off_uses_approved_order_directly():
    sheet = make_sheet("C1", [lp.LANG_EN_US], [product_label(2)])
    allowlist = lp.DescriptorAllowlist(language_table=False)
    window = make_window([sheet], budget=4, allowlist=allowlist)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
        strings={(2, lp.LANG_EN_US): lp.TextReceipt("Direct")},
    )
    report = lp.run_plan(lp.build_plan(window), make_backend([model]))

    assert not any(r.role == "language_table" for r in report.records)
    assert report.requests_used == 1
    assert row(report, "C1").verdict.value == "Direct"
    assert row(report, "C1").verdict.langid == lp.LANG_EN_US


# ---------------------------------------------------------------------------
# Sharing and connection identity
# ---------------------------------------------------------------------------


def test_successful_read_shared_for_same_connection_language_index():
    sheet = make_sheet(
        "C1", [lp.LANG_EN_US],
        [product_label(2, name="product"), product_label(2, name="product_alias")],
    )
    window = make_window([sheet], budget=6)
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
        strings={(2, lp.LANG_EN_US): lp.TextReceipt("SharedName")},
    )
    report = lp.run_plan(lp.build_plan(window), make_backend([model]))

    string_keys = [r.request.key for r in report.records if r.role == "string_read"]
    assert len(string_keys) == 1
    assert string_keys[0] == lp.RequestKey("C1", 2, lp.LANG_EN_US)
    assert row(report, "C1", "product").verdict.value == "SharedName"
    alias = row(report, "C1", "product_alias")
    assert alias.verdict.value == "SharedName"
    assert alias.verdict.shared is True
    assert report.cache_shared_hits == 1


def test_same_index_and_language_on_two_connections_is_not_shared():
    sheets = [
        make_sheet("C1", [lp.LANG_EN_US], [product_label(2)]),
        make_sheet("C2", [lp.LANG_EN_US], [product_label(2)]),
    ]
    window = make_window(sheets, budget=6)
    models = [
        lp.DescriptorModel(
            connection=make_connection("C1"),
            language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
            strings={(2, lp.LANG_EN_US): lp.TextReceipt("Same-looking")},
        ),
        lp.DescriptorModel(
            connection=make_connection("C2"),
            language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
            strings={(2, lp.LANG_EN_US): lp.TextReceipt("Same-looking")},
        ),
    ]
    report = lp.run_plan(lp.build_plan(window), make_backend(models))
    string_records = [r for r in report.records if r.role == "string_read"]
    assert {r.request.key.connection_id for r in string_records} == {"C1", "C2"}
    assert len(string_records) == 2


def test_shared_cache_reuses_success_across_two_windows_same_connection():
    sheet = make_sheet("C1", [lp.LANG_EN_US], [product_label(2)])
    window = make_window([sheet], budget=5)
    plan = lp.build_plan(window)
    cache = lp.ReadCache()

    first_model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
        strings={(2, lp.LANG_EN_US): lp.TextReceipt("CachedAcrossWindows")},
    )
    first = lp.run_plan(plan, make_backend([first_model]), cache=cache)
    assert first.requests_used == 2

    second_model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer((lp.LANG_EN_US,))),
        strings={},
    )
    second = lp.run_plan(plan, make_backend([second_model]), cache=cache)
    assert all(r.role == "language_table" for r in second.records)
    assert second.requests_used == 1
    assert row(second, "C1").verdict.value == "CachedAcrossWindows"
    assert row(second, "C1").verdict.shared is True


# ---------------------------------------------------------------------------
# Old vouchers / handoff / source verification
# ---------------------------------------------------------------------------


def test_voucher_handoff_matches_bus_port_model_but_never_self_or_other_port():
    voucher = lp.VoucherRecord(
        voucher_id="V1", connection_id="C1", bus=1, port_path=(2,), address=5,
        model="GSB-USB-X1",
        descriptor_indices={"product": 2},
        readings={"product": {lp.LANG_EN_US: "OLD-A"}},
        preferred_languages={"product": lp.LANG_EN_US},
    )
    registry = lp.VoucherRegistry([voucher])

    assert registry.handoff_for(make_connection("C2")) is not None
    assert registry.handoff_for(make_connection("C1")) is None
    assert registry.handoff_for(make_connection("C2", bus=2)) is None
    assert registry.handoff_for(make_connection("C2", model="OTHER-MODEL")) is None

    handoff = registry.handoff_for(make_connection("C2"))
    assert handoff.displayed_value("product") == "OLD-A"
    assert handoff.displayed_language("product") == lp.LANG_EN_US


def test_voucher_can_be_checked_against_still_present_source():
    voucher = lp.VoucherRecord(
        voucher_id="V1", connection_id="C1", bus=1, port_path=(2,), address=5,
        model="GSB-USB-X1",
        descriptor_indices={"product": 2},
        readings={"product": {lp.LANG_EN_US: "A", lp.LANG_JA_JP: "B"}},
        preferred_languages={"product": lp.LANG_EN_US},
    )
    model = lp.DescriptorModel(
        connection=make_connection("C1"),
        language_table=lp.RawReceipt(lp.build_language_table_buffer(
            (lp.LANG_EN_US, lp.LANG_JA_JP))),
        strings={
            (2, lp.LANG_EN_US): lp.TextReceipt("A"),
            (2, lp.LANG_JA_JP): lp.TextReceipt("B"),
        },
    )
    verification = lp.VoucherRegistry().verify_against_source(
        voucher, make_backend([model]))
    assert verification.verified is True
    assert {check.tag for check in verification.checks} == {"product"}

    tampered = lp.VoucherRecord(
        voucher_id="V2", connection_id="C1", bus=1, port_path=(2,),
        descriptor_indices={"product": 2},
        readings={"product": {lp.LANG_EN_US: "WRONG"}},
        preferred_languages={"product": lp.LANG_EN_US},
    )
    bad = lp.VoucherRegistry().verify_against_source(tampered, make_backend([model]))
    assert bad.verified is False
    assert bad.checks[0].matched is False

    missing_source = lp.VoucherRegistry().verify_against_source(
        voucher, make_backend([]))
    assert missing_source.verified is False
    assert missing_source.source_present is False


# ---------------------------------------------------------------------------
# Real pyusb adapter path (with a fake Device, no native backend)
# ---------------------------------------------------------------------------


def test_pyusb_adapter_drives_same_plan_and_translates_usb_error():
    table = lp.build_language_table_buffer((lp.LANG_EN_US, lp.LANG_JA_JP))
    device = FakePyUSBDevice({
        (0, 0): table,
        (2, lp.LANG_EN_US): usb_core.USBError("STALL", error_code=-9),
        (2, lp.LANG_JA_JP): lp.build_string_descriptor_buffer("B2-HW"),
    })
    sheet = make_sheet("C1", [lp.LANG_EN_US, lp.LANG_JA_JP], [product_label(2)])
    window = make_window([sheet], budget=5)
    backend = lp.PyUSBDescriptorBackend({"C1": device})

    report = lp.run_plan(lp.build_plan(window), backend)

    outcomes = [(r.request.key.langid, r.outcome) for r in report.records
                if r.role == "string_read"]
    assert outcomes == [
        (lp.LANG_EN_US, lp.Outcome.REJECTED),
        (lp.LANG_JA_JP, lp.Outcome.READ),
    ]
    assert row(report, "C1").verdict.value == "B2-HW"
    assert row(report, "C1").verdict.langid == lp.LANG_JA_JP
    assert any(call[1] == 0x06 for call in device.calls)


# ---------------------------------------------------------------------------
# Policy selection across the prediction set
# ---------------------------------------------------------------------------


def test_second_authorized_window_recovers_after_handoff_without_borrowing():
    scenarios = lp.canonical_scenarios()
    canonical_world = scenarios[0].world
    vouchers = lp.canonical_voucher()

    first_window = lp.canonical_window(budget=8)
    strict_config = lp.PolicyConfig(language_max_attempts=1)
    first_report = lp.run_plan(
        lp.build_plan(first_window, strict_config),
        lp.SimulatedDescriptorBackend(canonical_world),
        scenario_name="first-pass",
        vouchers=vouchers,
    )
    first_c2 = row(first_report, "C2", "product")
    assert first_c2.verdict.status is lp.Outcome.REJECTED
    assert first_c2.ledger_status is lp.Outcome.MISSING_EVIDENCE
    assert first_c2.displayed_value == "A"
    assert first_c2.verdict.value is None
    assert first_report.requests_used == 3

    second_sheet = make_sheet(
        "C2", [lp.LANG_JA_JP, lp.LANG_EN_US],
        [product_label(2), serial_label(0)],
    )
    second_window = make_window([second_sheet], budget=5, name="second-authorized-request")
    second_backend = lp.SimulatedDescriptorBackend({"C2": canonical_world["C2"]})
    second_report = lp.run_plan(
        lp.build_plan(second_window, lp.PolicyConfig(language_max_attempts=2)),
        second_backend,
        scenario_name="second-authorised",
        vouchers=vouchers,
    )

    second_c2 = row(second_report, "C2", "product")
    assert second_c2.verdict.status is lp.Outcome.READ
    assert second_c2.verdict.value == "B2"
    assert second_c2.verdict.langid == lp.LANG_JA_JP
    assert second_c2.ledger_status is lp.Outcome.READ
    assert second_c2.evidence_connection_id == "C2"
    assert second_report.requests_used == 3
    assert [(r.request.key.index, r.request.key.langid, r.attempt)
            for r in second_report.records] == [
        (0, 0, 1), (0, 0, 2), (2, lp.LANG_JA_JP, 1),
    ]


def test_naive_default_first_language_misses_second_sheet_but_plan_finds_b2():
    c2_model = lp.canonical_scenarios()[0].world["C2"]
    backend = lp.SimulatedDescriptorBackend({"C2": c2_model})

    # Naive shortcut: reuse the first claim's cached default first LANGID
    # (0x0409) on the address-reused second connection and fire one read.
    with pytest.raises(lp.ControlTransferRejected):
        backend.transfer(lp.ControlRequest(lp.RequestKey("C2", 2, lp.LANG_EN_US)))

    second_sheet = make_sheet(
        "C2", [lp.LANG_JA_JP, lp.LANG_EN_US], [product_label(2), serial_label(0)],
    )
    window = make_window([second_sheet], budget=5)
    plan = lp.build_plan(window, lp.PolicyConfig(language_max_attempts=2))
    report = lp.run_plan(
        plan,
        lp.SimulatedDescriptorBackend({"C2": c2_model}),
        vouchers=lp.canonical_voucher(),
    )
    assert row(report, "C2", "product").verdict.value == "B2"
    assert row(report, "C2", "product").verdict.langid == lp.LANG_JA_JP


def test_choose_recommended_plan_prefers_retry_and_reports_guarantee():
    window = lp.canonical_window()
    scenarios = lp.canonical_scenarios()
    vouchers = lp.canonical_voucher()
    recommendation = lp.choose_recommended_plan(window, scenarios, vouchers=vouchers)

    assert recommendation.plan.config.language_max_attempts == 2
    assert [candidate.config.language_max_attempts for candidate in recommendation.candidates] == [1, 2, 3]
    assert recommendation.worst_confirmed == 3
    assert recommendation.prediction.budget_feasible
    assert json.dumps(recommendation.prediction.to_dict(), ensure_ascii=False)
