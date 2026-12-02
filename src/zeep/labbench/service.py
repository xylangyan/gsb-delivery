"""One offline, contract-checked query service for both report generations."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Optional

from lxml import etree

from zeep import ns
from zeep.labbench import units
from zeep.labbench.models import (
    BatchReport,
    DetailScope,
    ExportResult,
    Group,
    Measurement,
    Occurrence,
    Quantity,
    Reconciliation,
    SamplePair,
    Status,
    export_error,
)
from zeep.labbench.parsing import (
    Contract,
    CurrentReportReader,
    LegacyReportReader,
    load_contract,
)
from zeep.wsdl.utils import etree_to_string

__all__ = ["LabBenchService"]

XSI_NIL = "{%s}nil" % ns.XSI
SOAP_BODY = "{%s}Body" % ns.SOAP_ENV_11


@dataclass(frozen=True)
class _Row:
    group: Group
    occurrence: Occurrence
    measurement: Measurement


def _coerce_source(source) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, str):
        stripped = source.lstrip()
        if stripped.startswith("<"):
            return source.encode("utf-8")
        path = Path(source)
        if path.exists():
            return path.read_bytes()
        return source.encode("utf-8")
    if isinstance(source, Path):
        return source.read_bytes()
    if hasattr(source, "read"):
        return source.read()
    raise TypeError("Expected response bytes, XML text or a file-like object")


def _canonical_amount(
    measurement: Measurement, canonical_unit: Optional[str]
) -> Optional[Decimal]:
    if (
        canonical_unit is None
        or measurement.native.amount is None
        or measurement.native.unit is None
    ):
        return None
    return units.convert(
        measurement.native.amount,
        measurement.native.unit,
        canonical_unit,
        context="measurement %s" % measurement.identity,
    )


def _first_ordinal(measurement: Measurement) -> tuple:
    if not measurement.occurrences:
        return (10**9, 10**9)
    first = min(
        measurement.occurrences,
        key=lambda occurrence: (occurrence.group_index, occurrence.item_index),
    )
    return (first.group_index, first.item_index)


class LabBenchService:
    """Read, reconcile and export lab reports without a real device.

    :param legacy_wsdl: Locked generation-1 WSDL.
    :param current_wsdl: Locked generation-2 WSDL.
    :param default_unit: Optional reporting unit used only for arithmetic.
    """

    def __init__(
        self,
        legacy_wsdl,
        current_wsdl,
        *,
        default_unit: Optional[str] = None,
    ):
        self.default_unit = units.normalize_unit(default_unit)
        self.legacy_contract: Contract = load_contract(legacy_wsdl)
        self.current_contract: Contract = load_contract(current_wsdl)
        self.legacy_reader = LegacyReportReader(legacy_wsdl)
        self.current_reader = CurrentReportReader(current_wsdl)

    # -- reading ---------------------------------------------------------

    def read(
        self,
        generation: str,
        source,
        *,
        batch_id: Optional[str] = None,
    ) -> BatchReport:
        payload = _coerce_source(source)
        if generation in ("v1", "legacy", 1):
            return self.legacy_reader.read(
                payload, batch_id=batch_id, default_unit=self.default_unit
            )
        if generation in ("v2", "current", 2):
            return self.current_reader.read(
                payload, batch_id=batch_id, default_unit=self.default_unit
            )
        raise ValueError("Unknown generation %r" % (generation,))

    def read_legacy(self, source, *, batch_id: Optional[str] = None):
        return self.read("v1", source, batch_id=batch_id)

    def read_current(self, source, *, batch_id: Optional[str] = None):
        return self.read("v2", source, batch_id=batch_id)

    # -- reconciliation --------------------------------------------------

    def reconcile(
        self,
        legacy_source=None,
        current_source=None,
        *,
        legacy_report: Optional[BatchReport] = None,
        current_report: Optional[BatchReport] = None,
        batch_id: Optional[str] = None,
    ) -> Reconciliation:
        if legacy_report is None:
            if legacy_source is None:
                raise ValueError("legacy_source or legacy_report is required")
            legacy_report = self.read("v1", legacy_source, batch_id=batch_id)
        if current_report is None:
            if current_source is None:
                raise ValueError("current_source or current_report is required")
            current_report = self.read("v2", current_source, batch_id=batch_id)

        canonical_unit = (
            self.default_unit
            or legacy_report.canonical_unit
            or current_report.canonical_unit
        )
        warnings = list(legacy_report.warnings) + list(current_report.warnings)

        legacy_total = self._total(legacy_report, canonical_unit, warnings, "legacy")
        current_total = self._total(current_report, canonical_unit, warnings, "current")

        samples = self.samples(
            legacy_report=legacy_report,
            current_report=current_report,
            batch_id=batch_id,
        )
        unmatched_legacy = tuple(
            item.legacy.identity
            for item in samples
            if item.legacy is not None and item.current is None
        )
        unmatched_current = tuple(
            item.current.identity
            for item in samples
            if item.current is not None and item.legacy is None
        )

        for report, label in (
            (legacy_report, "legacy"),
            (current_report, "current"),
        ):
            if report.scope == DetailScope.PARTIAL:
                warnings.append(
                    "%s report has partial details; total is a lower bound" % label
                )
            elif report.scope == DetailScope.SUBTOTAL_ONLY:
                warnings.append(
                    "%s report only proves a delivered subtotal; "
                    "details are not inferred" % label
                )

        return Reconciliation(
            batch_id=batch_id or legacy_report.batch_id or current_report.batch_id,
            canonical_unit=canonical_unit,
            legacy_total=legacy_total,
            current_total=current_total,
            legacy_scope=legacy_report.scope,
            current_scope=current_report.scope,
            warnings=tuple(dict.fromkeys(warnings)),
            unmatched_legacy=unmatched_legacy,
            unmatched_current=unmatched_current,
            samples=samples,
        )

    def samples(
        self,
        legacy_source=None,
        current_source=None,
        *,
        legacy_report: Optional[BatchReport] = None,
        current_report: Optional[BatchReport] = None,
        batch_id: Optional[str] = None,
    ) -> tuple:
        """Pair report rows by actual sample position, not by value alone.

        A pair requires the same sample id, the same display ordinal and an
        equivalent native quantity.  Rows with an equal sample number and an
        equal value at different positions therefore stay separate.
        """
        if legacy_report is None and legacy_source is not None:
            legacy_report = self.read("v1", legacy_source, batch_id=batch_id)
        if current_report is None and current_source is not None:
            current_report = self.read("v2", current_source, batch_id=batch_id)

        canonical_unit = (
            self.default_unit
            or (legacy_report.canonical_unit if legacy_report else None)
            or (current_report.canonical_unit if current_report else None)
        )
        legacy_items = list(legacy_report.measurements) if legacy_report else []
        current_items = list(current_report.measurements) if current_report else []

        rows: list[SamplePair] = []
        used: set = set()
        for left in legacy_items:
            match = None
            for right in current_items:
                if id(right) in used:
                    continue
                if self._pair(left, right, canonical_unit):
                    match = right
                    break
            if match is not None:
                used.add(id(match))
            rows.append(
                SamplePair(
                    batch_id=batch_id,
                    sample_id=left.sample_id
                    or (match.sample_id if match is not None else None),
                    ordinal=_first_ordinal(left)[1],
                    legacy=left,
                    current=match,
                )
            )
        for right in current_items:
            if id(right) in used:
                continue
            rows.append(
                SamplePair(
                    batch_id=batch_id,
                    sample_id=right.sample_id,
                    ordinal=_first_ordinal(right)[1],
                    legacy=None,
                    current=right,
                )
            )
        return tuple(rows)

    def _pair(self, left, right, canonical_unit) -> bool:
        if left.sample_id is None or right.sample_id is None:
            return False
        if left.sample_id != right.sample_id:
            return False
        if left.status != right.status:
            return False
        if left.status == Status.PENDING:
            return True
        left_value = _canonical_amount(left, canonical_unit)
        right_value = _canonical_amount(right, canonical_unit)
        if left_value is None or right_value is None:
            return False
        return left_value == right_value

    # -- export ----------------------------------------------------------

    def export_legacy(
        self, report: BatchReport, *, include_details: bool = True
    ) -> ExportResult:
        return self._export(
            report,
            self.legacy_contract,
            generation="v1",
            include_details=include_details,
        )

    def export_current(
        self, report: BatchReport, *, include_details: bool = True
    ) -> ExportResult:
        return self._export(
            report,
            self.current_contract,
            generation="v2",
            include_details=include_details,
        )

    def export_both(self, report: BatchReport) -> tuple:
        return self.export_legacy(report), self.export_current(report)

    def _rows(self, report: BatchReport) -> list:
        rows = []
        for group in report.groups:
            for occurrence in group.occurrences:
                measurement = _measurement_for(report, occurrence)
                if measurement is None:
                    continue
                rows.append(_Row(group, occurrence, measurement))
        return rows

    def _export(
        self,
        report: BatchReport,
        contract: Contract,
        *,
        generation: str,
        include_details: bool,
    ) -> ExportResult:
        envelope = etree.Element(
            "{%s}Envelope" % ns.SOAP_ENV_11,
            nsmap={"soap-env": ns.SOAP_ENV_11, "xsi": ns.XSI},
        )
        body = etree.SubElement(envelope, SOAP_BODY)
        payload = etree.SubElement(body, contract.qname)
        batch = etree.SubElement(payload, "Batch")
        if report.batch_id is not None:
            batch.set("id", str(report.batch_id))

        dropped: list[Measurement] = []
        warnings: list[str] = []
        shared_ids: dict = {}
        shared_measurements: dict = {}
        group_nodes: dict = {}

        if include_details:
            rows = self._rows(report)
            for row in rows:
                measurement = row.measurement
                if not measurement.safe_to_forward:
                    if measurement not in dropped:
                        dropped.append(measurement)
                    continue

                group_node = group_nodes.get(row.group.index)
                if group_node is None:
                    group_node = _group_node(batch, row.group, generation)
                    group_nodes[row.group.index] = group_node

                if (
                    measurement.reference_id is not None
                    or len(measurement.occurrences) > 1
                ):
                    shared_id = shared_ids.get(measurement.identity)
                    if shared_id is None:
                        shared_id = "ref-%d" % (len(shared_ids) + 1)
                        shared_ids[measurement.identity] = shared_id
                        shared_measurements[shared_id] = measurement
                    detail = etree.SubElement(group_node, "Detail")
                    detail.set("href", "#" + shared_id)
                else:
                    _direct_detail(group_node, measurement)

            # A subtotal-only group has no rows to export.  Preserve the
            # delivered subtotal rather than dropping the group entirely.
            if generation == "v1":
                for group in report.groups:
                    if group.index in group_nodes:
                        continue
                    if (
                        group.subtotal is None
                        and group.scope != DetailScope.SUBTOTAL_ONLY
                    ):
                        continue
                    group_node = _group_node(batch, group, generation)
                    group_nodes[group.index] = group_node
                    if group.subtotal is not None:
                        _measure_element(group_node, "Subtotal", group.subtotal)
                    elif group.index == 0 and report.total is not None:
                        subtotal = etree.SubElement(group_node, "Subtotal")
                        if report.canonical_unit is not None:
                            subtotal.set("unit", report.canonical_unit)
                        subtotal.text = units.format_decimal(report.total)
        else:
            for group in report.groups:
                group_node = group_nodes.get(group.index)
                if group_node is None:
                    group_node = _group_node(batch, group, generation)
                    group_nodes[group.index] = group_node
                if group.unit is not None:
                    group_node.set("unit", group.unit)
                if generation == "v1":
                    if group.subtotal is not None:
                        _measure_element(group_node, "Subtotal", group.subtotal)
                    elif group.index == 0 and report.total is not None:
                        subtotal = etree.SubElement(group_node, "Subtotal")
                        if report.canonical_unit is not None:
                            subtotal.set("unit", report.canonical_unit)
                        subtotal.text = units.format_decimal(report.total)
                if (
                    generation == "v2"
                    and group.unit is None
                    and group.unit_source == "inherited"
                ):
                    group_node.set("unitFrom", "previous")
        for shared_id, measurement in shared_measurements.items():
            _shared_element(batch, shared_id, measurement)

        if generation == "v2" and report.total is not None:
            reported = etree.SubElement(batch, "ReportedTotal")
            if report.canonical_unit is not None:
                reported.set("unit", report.canonical_unit)
            reported.text = units.format_decimal(report.total)

        xml = etree_to_string(envelope)
        result = ExportResult(
            generation=generation,
            xml=xml,
            report=report,
            dropped=tuple(dropped),
            warnings=tuple(warnings),
        )
        self._verify_readback(result, generation)
        return result

    def _verify_readback(self, result: ExportResult, generation):
        """Parse our own output through the target WSDL before returning it."""
        if generation == "v1":
            readback = self.legacy_reader.read(result.xml)
        else:
            readback = self.current_reader.read(result.xml)
        if result.report.batch_id != readback.batch_id:
            raise export_error("Export readback changed the batch identity")
        if result.report.total is None:
            return
        if readback.total is None:
            raise export_error("Export readback lost the provable total")
        expected = result.report.total
        actual = readback.total
        if (
            result.report.canonical_unit is not None
            and readback.canonical_unit is not None
            and result.report.canonical_unit != readback.canonical_unit
        ):
            actual = units.convert(
                actual,
                readback.canonical_unit,
                result.report.canonical_unit,
                context="export readback",
            )
        if expected != actual:
            raise export_error(
                "Export readback total changed from %s to %s"
                % (units.format_decimal(expected), units.format_decimal(actual))
            )

    # -- totals ----------------------------------------------------------

    def _total(
        self,
        report: BatchReport,
        canonical_unit: Optional[str],
        warnings: list,
        label: str,
    ) -> Optional[Decimal]:
        total = report.total
        if total is None:
            return None
        if report.canonical_unit is None or canonical_unit is None:
            return total
        try:
            return units.convert(
                total,
                report.canonical_unit,
                canonical_unit,
                context="%s total" % label,
            )
        except units.UnitError as exc:
            warnings.append(str(exc))
            return None

    # -- report helpers --------------------------------------------------

    def summary(self, report: BatchReport) -> dict:
        return report.as_dict()


def _measurement_for(
    report: BatchReport, occurrence: Occurrence
) -> Optional[Measurement]:
    for measurement in report.measurements:
        if occurrence in measurement.occurrences:
            return measurement
    if occurrence.reference_id is not None:
        return report.measurement_for("ref:%s" % occurrence.reference_id)
    return None


def _group_node(batch: etree._Element, group: Group, generation: str):
    node = etree.SubElement(batch, "Group")
    if group.key is not None:
        node.set("key", str(group.key))
    if group.audience is not None:
        node.set("audience", str(group.audience))
    if group.unit is not None:
        node.set("unit", group.unit)
    elif generation == "v2" and group.index > 0:
        node.set("unitFrom", "previous")
    return node


def _direct_detail(group_node: etree._Element, measurement: Measurement) -> None:
    detail = etree.SubElement(group_node, "Detail")
    if measurement.sample_id is not None:
        sample = etree.SubElement(detail, "SampleId")
        sample.text = measurement.sample_id
    amount = etree.SubElement(detail, "Amount")
    if measurement.status == Status.PENDING:
        amount.set(XSI_NIL, "true")
        return
    unit = units.unit_or_error(
        measurement.native.unit,
        context="measurement %s" % measurement.identity,
    )
    amount.set("unit", unit)
    amount.text = units.format_decimal(measurement.native.amount)


def _shared_element(
    batch: etree._Element, shared_id: str, measurement: Measurement
) -> etree._Element:
    node = etree.SubElement(batch, "Shared")
    node.set("id", shared_id)
    if measurement.sample_id is not None:
        sample = etree.SubElement(node, "SampleId")
        sample.text = measurement.sample_id
    amount = etree.SubElement(node, "Amount")
    if measurement.status == Status.PENDING:
        amount.set(XSI_NIL, "true")
        return node
    unit = units.unit_or_error(
        measurement.native.unit,
        context="measurement %s" % measurement.identity,
    )
    amount.set("unit", unit)
    amount.text = units.format_decimal(measurement.native.amount)
    return node


def _measure_element(parent, name: str, quantity: Quantity) -> None:
    node = etree.SubElement(parent, name)
    if quantity.unit is not None:
        node.set("unit", quantity.unit)
    if quantity.amount is not None:
        node.text = units.format_decimal(quantity.amount)
