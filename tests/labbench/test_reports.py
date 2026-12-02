from decimal import Decimal
from pathlib import Path

import pytest

from zeep.labbench import (
    DetailScope,
    LabBenchService,
    Status,
)
from zeep.labbench.models import ContractError
from zeep.labbench.units import convert

FIXTURES = Path(__file__).parent


@pytest.fixture()
def service():
    return LabBenchService(
        FIXTURES / "wsdl" / "labbench_v1.wsdl",
        FIXTURES / "wsdl" / "labbench_v2.wsdl",
        default_unit="mg",
    )


def response(name: str) -> bytes:
    return (FIXTURES / "responses" / name).read_bytes()


def test_shared_reference_counts_once(service):
    report = service.read("v1", response("v1_shared_reference.xml"))

    assert report.batch_id == "BATCH-100"
    assert report.scope == DetailScope.COMPLETE
    assert len(report.measurements) == 4
    assert report.measured_total == 900
    assert report.reported_total.amount == 900

    shared = report.measurement_for("ref:shared-S200")
    assert shared is not None
    assert shared.sample_id == "S-200"
    assert shared.native.amount == 300
    assert shared.native.unit == "mg"
    assert {item.group_index for item in shared.occurrences} == {0, 1}


def test_same_number_same_value_is_a_separate_measurement(service):
    report = service.read("v1", response("v1_shared_reference.xml"))

    shared = report.measurement_for("ref:shared-S200")
    lookalike = report.measurement_for("v1:g0:i1:S-200")

    assert shared is not None and lookalike is not None
    assert shared.identity != lookalike.identity
    assert shared.sample_id == lookalike.sample_id == "S-200"
    assert shared.native == lookalike.native
    assert report.measured_total == 900


def test_reference_is_displayed_in_each_groups_unit(service):
    report = service.read("v1", response("v1_shared_reference.xml"))

    shared = report.measurement_for("ref:shared-S200")
    by_group = {item.group_index: item for item in shared.occurrences}

    assert by_group[0].display_amount == 300
    assert by_group[0].display_unit == "mg"
    assert by_group[1].display_amount == convert(300, "mg", "g")
    assert by_group[1].display_unit == "g"
    assert shared.native.unit == "mg"


def test_group_subtotal_disagrees_with_display_only_details(service):
    report = service.read("v1", response("v1_shared_reference.xml"))

    analyst = report.groups[0]
    reviewer = report.groups[1]

    assert analyst.subtotal.amount == 900
    assert analyst.measured_subtotal == 900
    assert analyst.subtotal_matches is True
    assert reviewer.subtotal.amount == convert(300, "mg", "g")
    assert reviewer.measured_subtotal == convert(300, "mg", "g")
    assert reviewer.subtotal_matches is True


def test_current_inherits_unit_and_keeps_nil_pending(service):
    report = service.read("v2", response("v2_inherited_unit_pending.xml"))

    assert report.batch_id == "BATCH-200"
    assert report.scope == DetailScope.PARTIAL
    assert [group.unit for group in report.groups] == ["mg", "mg"]
    assert [group.unit_source for group in report.groups] == ["group", "inherited"]

    third = report.measurement_for("v2:g1:i0:S-302")
    pending = report.measurement_for("v2:g1:i1:S-303")

    assert third.native.amount == Decimal("0.5")
    assert third.native.unit == "g"
    assert third.occurrences[0].display_amount == convert(Decimal("0.5"), "g", "mg")
    assert third.occurrences[0].display_unit == "mg"
    assert pending.status == Status.PENDING
    assert pending.native.amount is None
    assert pending.safe_to_forward is True
    assert report.measured_total == 1100


def test_subtotal_only_batch_does_not_fabricate_details(service):
    report = service.read("v1", response("v1_subtotal_only.xml"))

    assert report.scope == DetailScope.SUBTOTAL_ONLY
    assert report.measurements == ()
    assert report.total == 700
    assert report.total_complete is True
    assert report.groups[0].scope == DetailScope.SUBTOTAL_ONLY


def test_reconcile_shared_reference_with_current(service):
    legacy = service.read("v1", response("v1_shared_reference.xml"))
    current = service.read("v2", response("v2_same_numbers.xml"))

    result = service.reconcile(legacy_report=legacy, current_report=current)

    assert result.totals_match is True
    assert result.legacy_total == result.current_total == 900
    assert result.complete is True
    assert result.unmatched_legacy == ()
    assert result.unmatched_current == ()
    assert len(result.samples) == 4


def test_export_reads_back_through_both_contracts(service):
    source = service.read("v1", response("v1_shared_reference.xml"))

    legacy_export = service.export_legacy(source)
    current_export = service.export_current(source)

    legacy_readback = service.read("v1", legacy_export.xml)
    current_readback = service.read("v2", current_export.xml)

    for readback in (legacy_readback, current_readback):
        assert readback.batch_id == "BATCH-100"
        assert readback.total == 900
        assert readback.scope == DetailScope.COMPLETE
        assert len(readback.measurements) == 4

    shared = current_readback.measurement_for("ref:ref-1")
    assert shared is not None
    assert len(shared.occurrences) == 2


def test_export_preserves_pending_nil(service):
    source = service.read("v2", response("v2_inherited_unit_pending.xml"))

    for export in (service.export_legacy(source), service.export_current(source)):
        readback = service.read(export.generation, export.xml)
        pending = [item for item in readback.measurements if item.sample_id == "S-303"]
        assert len(pending) == 1
        assert pending[0].status == Status.PENDING


def test_export_subtotal_only_keeps_scope(service):
    source = service.read("v1", response("v1_subtotal_only.xml"))

    export = service.export_legacy(source)
    readback = service.read("v1", export.xml)

    assert readback.scope == DetailScope.SUBTOTAL_ONLY
    assert readback.total == 700
    assert readback.measurements == ()


def test_unreferenced_shared_node_is_not_counted(service):
    report = service.read("v1", response("v1_shared_reference.xml"))

    assert len(report.measurements) == 4
    assert report.measured_total == 900
    assert all(item.identity != "v1:g0:i0:S-200" for item in report.measurements)


def test_inherited_item_unit_is_not_rewritten_to_default(service):
    report = service.read("v2", response("v2_inherited_unit_pending.xml"))

    third = report.measurement_for("v2:g1:i0:S-302")
    assert third.native.unit == "g"
    assert third.native.amount == Decimal("0.5")
    assert third.native.amount != convert(Decimal("0.5"), "g", "mg")


def test_wrong_generation_payload_is_rejected(service):
    with pytest.raises(ContractError):
        service.read("v2", response("v1_shared_reference.xml"))
