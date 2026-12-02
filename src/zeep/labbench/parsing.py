"""Contract-first readers for the two lab-bench SOAP report generations.

The readers parse the supplied response XML against a locked local WSDL.  They
do not invoke SOAP multiref expansion: that pass moves referenced nodes and
removes them from the document, which destroys the source identity needed to
count a shared subtotal once.  Reference identity is resolved here explicitly.

Units are never inherited from an unrelated default.  A unit is taken from the
value itself, then from the nearest group that explicitly declares it, and only
then from the previous group in document order, recording which rule was used.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from lxml import etree

from zeep import ns
from zeep.labbench import units
from zeep.labbench.models import (
    BatchReport,
    DetailScope,
    Group,
    Measurement,
    Occurrence,
    Quantity,
    Status,
    contract_error,
)
from zeep.loader import parse_xml
from zeep.transports import Transport
from zeep.wsdl import Document

__all__ = [
    "Contract",
    "CurrentReportReader",
    "LegacyReportReader",
    "load_contract",
    "read_current_response",
    "read_legacy_response",
]

XSI_NIL = "{%s}nil" % ns.XSI
SOAP_BODY = "{%s}Body" % ns.SOAP_ENV_11


class _LocalTransport(Transport):
    """Transport for locked WSDL/XSD fixtures; never contacts a network."""

    def __init__(self, base_dir: Path):
        super().__init__(cache=None)
        self.base_dir = Path(base_dir)

    def load(self, url):
        target = str(url)
        parsed = urlparse(target)
        if parsed.scheme not in ("", "file"):
            raise contract_error(
                "Locked contract attempted a network load of %r" % target
            )
        path = Path(parsed.path if parsed.scheme == "file" else target)
        if not path.is_absolute():
            path = self.base_dir / path
        return path.read_bytes()


class _ResponseTransport:
    """Fail closed if a response tries to load external content."""

    def load(self, url):
        raise contract_error("Response contains an external reference %r" % url)


def _qname(value: str, nsmap: dict) -> etree.QName:
    if value.startswith("{"):
        return etree.QName(value)
    prefix, _, localname = value.partition(":")
    if localname:
        namespace = nsmap.get(prefix)
        if namespace is None:
            raise contract_error("Unknown prefix %r in %r" % (prefix, value))
        return etree.QName(namespace, localname)
    return etree.QName(value)


class Contract:
    """A locked WSDL shared by the reader and the corresponding exporter."""

    def __init__(self, wsdl_path):
        self.wsdl_path = Path(wsdl_path)
        if not self.wsdl_path.exists():
            raise contract_error("Locked WSDL not found: %s" % self.wsdl_path)
        self.transport = _LocalTransport(self.wsdl_path.parent)
        self.document = Document(str(self.wsdl_path), self.transport)
        self.schema = self.document.types

        elements = [
            part.element
            for message in self.document.messages.values()
            for part in message.parts.values()
            if part.element is not None
        ]
        if len(elements) != 1:
            raise contract_error(
                "Locked WSDL %s must declare exactly one element part" % self.wsdl_path
            )
        self.element = elements[0]
        self.qname = etree.QName(self.element.qname)
        self.namespace = self.qname.namespace

    def read_payload(self, source: bytes) -> etree._Element:
        try:
            document = parse_xml(source, transport=_ResponseTransport())
        except Exception as exc:
            if isinstance(exc, ValueError):
                raise
            raise contract_error("Invalid response XML: %s" % exc) from exc

        body = document.find(SOAP_BODY)
        if body is None:
            raise contract_error("Response has no SOAP 1.1 Body")
        children = list(body)
        if len(children) != 1:
            raise contract_error(
                "Response body must contain exactly one payload, found %d"
                % len(children)
            )
        payload = children[0]
        actual = etree.QName(payload.tag)
        if (actual.namespace, actual.localname) != (
            self.qname.namespace,
            self.qname.localname,
        ):
            raise contract_error(
                "Response payload %s does not match locked element %s"
                % (actual.text, self.qname.text)
            )
        return payload

    def parse(self, source: bytes):
        payload = self.read_payload(source)
        parsed = self.element.parse(payload, self.schema)
        return parsed, payload


def load_contract(wsdl_path) -> Contract:
    return Contract(wsdl_path)


def _children(node: etree._Element, localname: str) -> list:
    return [child for child in node if etree.QName(child).localname == localname]


def _child(node: etree._Element, localname: str) -> Optional[etree._Element]:
    for child in node:
        if etree.QName(child).localname == localname:
            return child
    return None


def _text(node: Optional[etree._Element]) -> Optional[str]:
    if node is None or node.get(XSI_NIL) in ("true", "1"):
        return None
    text = node.text
    return None if text is None or not text.strip() else text.strip()


def _attr(node: Optional[etree._Element], name: str) -> Optional[str]:
    return None if node is None else node.get(name)


def _xpath(node: etree._Element) -> str:
    return node.getroottree().getpath(node)


def _measure(
    node: Optional[etree._Element],
    *,
    fallback_unit: Optional[str],
    unit_source: str,
) -> tuple[Optional[Decimal], Optional[str], str, Status]:
    """Read a MeasureType-like node without inventing an amount or unit."""
    if node is None:
        return None, fallback_unit, unit_source, Status.PENDING

    explicit_unit = units.normalize_unit(_attr(node, "unit"))
    if explicit_unit is not None:
        unit = explicit_unit
        source = "value"
    else:
        unit = fallback_unit
        source = unit_source

    if node.get(XSI_NIL) in ("true", "1"):
        return None, unit, source, Status.PENDING

    text = _text(node)
    if text is None:
        return None, unit, source, Status.PENDING

    amount = units.parse_decimal(text, context=etree.QName(node).localname)
    return amount, unit, source, Status.MEASURED


def _shared_node(payload: etree._Element, reference_id: str):
    matches = payload.xpath("//*[@id=$id]", id=reference_id)
    if len(matches) > 1:
        raise contract_error("Duplicate shared id %r" % reference_id)
    return matches[0] if matches else None


def _canonical_unit(
    measurements: list[Measurement], preferred: Optional[str]
) -> Optional[str]:
    preferred = units.normalize_unit(preferred)
    if preferred is not None and units.is_known(preferred):
        return preferred
    seen = {
        units.dimension(item.native.unit)
        for item in measurements
        if item.native.unit is not None
    }
    if len(seen) != 1:
        return None
    return units.normalize_unit(
        next(item.native.unit for item in measurements if item.native.unit is not None)
    )


def _measured_total(
    measurements: list[Measurement], canonical_unit: Optional[str]
) -> Optional[Decimal]:
    if canonical_unit is None:
        return None
    total = Decimal(0)
    found = False
    for item in measurements:
        if not item.aggregatable:
            continue
        total += units.convert(
            item.native.amount,
            item.native.unit,
            canonical_unit,
            context="measurement %s" % item.identity,
        )
        found = True
    return total if found else None


def _merge(measurements: list[Measurement]) -> list[Measurement]:
    """Merge only measurements with the same source reference identity."""
    result: list[Measurement] = []
    by_identity: dict = {}
    for item in measurements:
        existing = by_identity.get(item.identity)
        if existing is None:
            by_identity[item.identity] = item
            result.append(item)
            continue

        occurrences = existing.occurrences + tuple(
            occurrence
            for occurrence in item.occurrences
            if occurrence not in existing.occurrences
        )
        native = existing.native
        status = existing.status
        if native.amount is None and item.native.amount is not None:
            native = item.native
        if status == Status.UNKNOWN and item.status != Status.UNKNOWN:
            status = item.status
        merged = Measurement(
            identity=existing.identity,
            sample_id=existing.sample_id or item.sample_id,
            native=native,
            status=status,
            occurrences=occurrences,
            reference_id=existing.reference_id,
            source_xpath=existing.source_xpath or item.source_xpath,
            unit_missing=existing.unit_missing and item.unit_missing,
        )
        by_identity[item.identity] = merged
        result[result.index(existing)] = merged
    return result


def _report_scope(groups: list[Group], measurements: list[Measurement]):
    if not groups:
        return DetailScope.UNAVAILABLE
    scopes = {group.scope for group in groups}
    if scopes == {DetailScope.SUBTOTAL_ONLY}:
        return DetailScope.SUBTOTAL_ONLY
    if DetailScope.UNAVAILABLE in scopes or DetailScope.SUBTOTAL_ONLY in scopes:
        return DetailScope.PARTIAL
    if any(item.status in (Status.PENDING, Status.UNKNOWN) for item in measurements):
        return DetailScope.PARTIAL
    if any(not item.native.complete for item in measurements if item.aggregatable):
        return DetailScope.PARTIAL
    return DetailScope.COMPLETE


class _BaseReader:
    generation = ""
    contract: Contract

    def _read(self, source: bytes):
        if not isinstance(source, bytes):
            raise TypeError("Response source must be bytes")
        parsed, payload = self.contract.parse(source)
        batch = _child(payload, "Batch")
        if batch is None:
            raise contract_error("%s response has no Batch element" % self.generation)
        return parsed, payload, batch

    def _resolve_reference(
        self,
        payload: etree._Element,
        *,
        group_index: int,
        reference_id: str,
        fallback_unit: Optional[str],
    ):
        shared = _shared_node(payload, reference_id)
        if shared is None:
            return None, (
                "Group %d references unknown shared id %r" % (group_index, reference_id)
            )
        return shared, None


class LegacyReportReader(_BaseReader):
    """Read a generation-1 report: group subtotal plus optional details."""

    generation = "v1"

    def __init__(self, wsdl_path):
        self.contract = load_contract(wsdl_path)

    def read(
        self,
        source: bytes,
        *,
        batch_id: Optional[str] = None,
        default_unit: Optional[str] = None,
    ) -> BatchReport:
        _parsed, payload, batch = self._read(source)
        group_nodes = _children(batch, "Group")
        groups: list[Group] = []
        collected: list[Measurement] = []
        warnings: list[str] = []
        inherited_unit = units.normalize_unit(default_unit)
        reported_total = None

        for group_index, group_node in enumerate(group_nodes):
            group_key = _attr(group_node, "key")
            audience = _attr(group_node, "audience")
            explicit_unit = units.normalize_unit(_attr(group_node, "unit"))
            if explicit_unit is not None:
                group_unit = explicit_unit
                group_unit_source = "group"
                inherited_unit = explicit_unit
            elif inherited_unit is not None:
                group_unit = inherited_unit
                group_unit_source = "inherited"
            else:
                group_unit = None
                group_unit_source = "missing"

            subtotal_node = _child(group_node, "Subtotal")
            subtotal_amount, subtotal_unit, subtotal_source, _ = _measure(
                subtotal_node,
                fallback_unit=group_unit,
                unit_source=group_unit_source,
            )
            if subtotal_amount is None:
                subtotal = None
            else:
                subtotal = Quantity(subtotal_amount, subtotal_unit)

            if group_index == 0:
                reported_node = _child(group_node, "ReportedTotal")
                if reported_node is None:
                    reported_node = subtotal_node
                if reported_node is not None:
                    amount, unit, _, _ = _measure(
                        reported_node,
                        fallback_unit=group_unit,
                        unit_source=group_unit_source,
                    )
                    if amount is not None:
                        reported_total = Quantity(amount, unit)

            occurrences: list[Occurrence] = []
            detail_nodes = _children(group_node, "Detail")
            previous_item_unit = None
            for item_index, detail_node in enumerate(detail_nodes):
                href = _attr(detail_node, "href")
                reference_id = href[1:] if href and href.startswith("#") else None
                sample_id = _text(_child(detail_node, "SampleId"))
                amount_node = _child(detail_node, "Amount")

                detail_fallback = group_unit or previous_item_unit
                detail_fallback_source = (
                    group_unit_source
                    if group_unit is not None
                    else "previous_item"
                    if previous_item_unit is not None
                    else "missing"
                )

                if reference_id is not None:
                    shared, problem = self._resolve_reference(
                        payload,
                        group_index=group_index,
                        reference_id=reference_id,
                        fallback_unit=detail_fallback,
                    )
                    if problem is not None:
                        warnings.append(problem)
                        amount = None
                        unit = detail_fallback
                        unit_source = detail_fallback_source
                        status = Status.UNKNOWN
                        source_xpath = _xpath(detail_node)
                    else:
                        sample_id = sample_id or _text(_child(shared, "SampleId"))
                        shared_amount = _child(shared, "Subtotal")
                        if shared_amount is None:
                            shared_amount = _child(shared, "Amount")
                        amount, unit, unit_source, status = _measure(
                            shared_amount,
                            fallback_unit=units.normalize_unit(_attr(shared, "unit"))
                            or detail_fallback,
                            unit_source=(
                                "shared"
                                if _attr(shared, "unit")
                                else detail_fallback_source
                            ),
                        )
                        source_xpath = _xpath(shared)
                    identity = "ref:%s" % reference_id
                else:
                    amount, unit, unit_source, status = _measure(
                        amount_node,
                        fallback_unit=detail_fallback,
                        unit_source=detail_fallback_source,
                    )
                    source_xpath = _xpath(detail_node)
                    identity = "v1:g%d:i%d:%s" % (
                        group_index,
                        item_index,
                        sample_id if sample_id is not None else "",
                    )
                if unit is not None:
                    previous_item_unit = unit

                # A referenced measurement is displayed at this group's unit
                # even when its authoritative value has another unit.
                display_amount = amount
                display_unit = unit
                if amount is not None and unit is not None and group_unit is not None:
                    try:
                        display_amount = units.convert(
                            amount,
                            unit,
                            group_unit,
                            context="group %d display value" % group_index,
                        )
                        display_unit = group_unit
                    except units.UnitError:
                        display_unit = unit

                occurrence = Occurrence(
                    group_index=group_index,
                    group_key=group_key,
                    audience=audience,
                    item_index=item_index,
                    display_amount=display_amount,
                    display_unit=display_unit,
                    unit_source=unit_source,
                    xpath=_xpath(detail_node),
                    reference_id=reference_id,
                )
                occurrences.append(occurrence)
                collected.append(
                    Measurement(
                        identity=identity,
                        sample_id=sample_id,
                        native=Quantity(amount, unit),
                        status=status,
                        occurrences=(occurrence,),
                        reference_id=reference_id,
                        source_xpath=source_xpath,
                        unit_missing=(status == Status.MEASURED and unit is None),
                    )
                )

            if subtotal is None:
                group_scope = (
                    DetailScope.UNAVAILABLE if not detail_nodes else DetailScope.PARTIAL
                )
            elif detail_nodes:
                group_scope = DetailScope.COMPLETE
            else:
                group_scope = DetailScope.SUBTOTAL_ONLY

            groups.append(
                Group(
                    index=group_index,
                    key=group_key,
                    audience=audience,
                    unit=group_unit,
                    unit_source=group_unit_source,
                    subtotal=subtotal,
                    subtotal_unit_source=subtotal_source,
                    occurrences=tuple(occurrences),
                    scope=group_scope,
                )
            )

        measurements = _merge(collected)
        canonical_unit = _canonical_unit(measurements, default_unit)
        measured_total = _measured_total(measurements, canonical_unit)

        groups = _annotate_subtotals(groups, measurements, canonical_unit)

        if reported_total is None:
            reported_total = Quantity(None, None)

        return BatchReport.from_source(
            generation=self.generation,
            source=source,
            batch_id=batch_id or _attr(batch, "id"),
            groups=tuple(groups),
            measurements=tuple(measurements),
            reported_total=(
                reported_total if reported_total.amount is not None else None
            ),
            canonical_unit=canonical_unit,
            measured_total=measured_total,
            scope=_report_scope(groups, measurements),
            warnings=tuple(dict.fromkeys(warnings)),
        )


class CurrentReportReader(_BaseReader):
    """Read a generation-2 report: detail array with per-group unit options."""

    generation = "v2"

    def __init__(self, wsdl_path):
        self.contract = load_contract(wsdl_path)

    def read(
        self,
        source: bytes,
        *,
        batch_id: Optional[str] = None,
        default_unit: Optional[str] = None,
    ) -> BatchReport:
        _parsed, payload, batch = self._read(source)
        group_nodes = _children(batch, "Group")
        groups: list[Group] = []
        collected: list[Measurement] = []
        warnings: list[str] = []
        inherited_unit = units.normalize_unit(default_unit)

        for group_index, group_node in enumerate(group_nodes):
            group_key = _attr(group_node, "key")
            audience = _attr(group_node, "audience")
            explicit_unit = units.normalize_unit(_attr(group_node, "unit"))
            if explicit_unit is not None:
                group_unit = explicit_unit
                group_unit_source = "group"
                inherited_unit = explicit_unit
            elif inherited_unit is not None:
                group_unit = inherited_unit
                group_unit_source = "inherited"
            else:
                group_unit = None
                group_unit_source = "missing"

            occurrences: list[Occurrence] = []
            detail_nodes = _children(group_node, "Detail")
            previous_item_unit = None
            for item_index, detail_node in enumerate(detail_nodes):
                href = _attr(detail_node, "href")
                reference_id = href[1:] if href and href.startswith("#") else None
                sample_id = _text(_child(detail_node, "SampleId"))

                detail_fallback = group_unit or previous_item_unit
                detail_fallback_source = (
                    group_unit_source
                    if group_unit is not None
                    else "previous_item"
                    if previous_item_unit is not None
                    else "missing"
                )

                if reference_id is not None:
                    shared, problem = self._resolve_reference(
                        payload,
                        group_index=group_index,
                        reference_id=reference_id,
                        fallback_unit=detail_fallback,
                    )
                    if problem is not None:
                        warnings.append(problem)
                        amount = None
                        unit = detail_fallback
                        unit_source = detail_fallback_source
                        status = Status.UNKNOWN
                    else:
                        sample_id = sample_id or _text(_child(shared, "SampleId"))
                        amount, unit, unit_source, status = _measure(
                            _child(shared, "Amount"),
                            fallback_unit=units.normalize_unit(_attr(shared, "unit"))
                            or detail_fallback,
                            unit_source=(
                                "shared"
                                if _attr(shared, "unit")
                                else detail_fallback_source
                            ),
                        )
                    identity = "ref:%s" % reference_id
                else:
                    amount, unit, unit_source, status = _measure(
                        _child(detail_node, "Amount"),
                        fallback_unit=detail_fallback,
                        unit_source=detail_fallback_source,
                    )
                    identity = "v2:g%d:i%d:%s" % (
                        group_index,
                        item_index,
                        sample_id if sample_id is not None else "",
                    )
                if unit is not None:
                    previous_item_unit = unit

                display_amount = amount
                display_unit = unit
                if amount is not None and unit is not None and group_unit is not None:
                    try:
                        display_amount = units.convert(
                            amount,
                            unit,
                            group_unit,
                            context="group %d display value" % group_index,
                        )
                        display_unit = group_unit
                    except units.UnitError:
                        display_unit = unit

                occurrence = Occurrence(
                    group_index=group_index,
                    group_key=group_key,
                    audience=audience,
                    item_index=item_index,
                    display_amount=display_amount,
                    display_unit=display_unit,
                    unit_source=unit_source,
                    xpath=_xpath(detail_node),
                    reference_id=reference_id,
                )
                occurrences.append(occurrence)
                collected.append(
                    Measurement(
                        identity=identity,
                        sample_id=sample_id,
                        native=Quantity(amount, unit),
                        status=status,
                        occurrences=(occurrence,),
                        reference_id=reference_id,
                        source_xpath=_xpath(detail_node),
                        unit_missing=(status == Status.MEASURED and unit is None),
                    )
                )

            groups.append(
                Group(
                    index=group_index,
                    key=group_key,
                    audience=audience,
                    unit=group_unit,
                    unit_source=group_unit_source,
                    occurrences=tuple(occurrences),
                    scope=(
                        DetailScope.COMPLETE
                        if detail_nodes
                        else DetailScope.UNAVAILABLE
                    ),
                )
            )

        measurements = _merge(collected)
        canonical_unit = _canonical_unit(measurements, default_unit)
        measured_total = _measured_total(measurements, canonical_unit)
        groups = _annotate_subtotals(groups, measurements, canonical_unit)

        reported_node = _child(batch, "ReportedTotal")
        amount, unit, _, _ = _measure(
            reported_node,
            fallback_unit=canonical_unit,
            unit_source="reported",
        )
        reported_total = None
        if reported_node is not None and (
            amount is not None or reported_node.get(XSI_NIL) in ("true", "1")
        ):
            reported_total = Quantity(amount, unit)

        return BatchReport.from_source(
            generation=self.generation,
            source=source,
            batch_id=batch_id or _attr(batch, "id"),
            groups=tuple(groups),
            measurements=tuple(measurements),
            reported_total=reported_total,
            canonical_unit=canonical_unit,
            measured_total=measured_total,
            scope=_report_scope(groups, measurements),
            warnings=tuple(dict.fromkeys(warnings)),
        )


def _annotate_subtotals(
    groups: list[Group],
    measurements: list[Measurement],
    canonical_unit: Optional[str],
) -> list[Group]:
    occurrences = {
        (occurrence.group_index, occurrence.reference_id or occurrence.xpath): item
        for item in measurements
        for occurrence in item.occurrences
    }
    result = []
    for group in groups:
        if group.subtotal is None or group.subtotal.amount is None:
            if group.subtotal is not None and group.scope == DetailScope.SUBTOTAL_ONLY:
                result.append(group)
            else:
                result.append(group)
            continue
        measured = Decimal(0)
        found = False
        for occurrence in group.occurrences:
            key = (
                occurrence.group_index,
                occurrence.reference_id or occurrence.xpath,
            )
            item = occurrences.get(key)
            if item is None or not item.aggregatable:
                continue
            if group.unit is None:
                continue
            measured += units.convert(
                item.native.amount,
                item.native.unit,
                group.unit,
                context="group %d subtotal" % group.index,
            )
            found = True
        measured_value = measured if found else None
        matches = None
        if (
            measured_value is not None
            and group.subtotal.unit is not None
            and group.unit is not None
        ):
            declared = units.convert(
                group.subtotal.amount,
                group.subtotal.unit,
                group.unit,
                context="group %d declared subtotal" % group.index,
            )
            matches = declared == measured_value
        result.append(
            Group(
                index=group.index,
                key=group.key,
                audience=group.audience,
                unit=group.unit,
                unit_source=group.unit_source,
                subtotal=group.subtotal,
                subtotal_unit_source=group.subtotal_unit_source,
                occurrences=group.occurrences,
                measured_subtotal=measured_value,
                subtotal_matches=matches,
                scope=group.scope,
            )
        )
    return result


def read_legacy_response(
    wsdl_path,
    source: bytes,
    *,
    batch_id: Optional[str] = None,
    default_unit: Optional[str] = None,
) -> BatchReport:
    return LegacyReportReader(wsdl_path).read(
        source, batch_id=batch_id, default_unit=default_unit
    )


def read_current_response(
    wsdl_path,
    source: bytes,
    *,
    batch_id: Optional[str] = None,
    default_unit: Optional[str] = None,
) -> BatchReport:
    return CurrentReportReader(wsdl_path).read(
        source, batch_id=batch_id, default_unit=default_unit
    )
