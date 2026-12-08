"""Catalog data model shared by the planner, store, and verifier."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from edtf.catalog.calendar import MAX_YEAR, MIN_YEAR, parse_iso_date
from edtf.catalog.labels import Coverage, LabelError, expand_edtf


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    raise ValueError(f"expected a list, got {type(value).__name__}")


def _range_from_value(value) -> tuple[int, int]:
    try:
        return _parse_range_value(value)
    except ValueError as exc:
        raise ValueError(f"invalid Gregorian range {value!r}: {exc}") from exc


def _parse_range_value(value) -> tuple[int, int]:
    if isinstance(value, str):
        if "/" in value:
            start, end = value.split("/", 1)
            return parse_iso_date(start), parse_iso_date(end)
        return parse_iso_date(value), parse_iso_date(value)
    if isinstance(value, dict):
        start = value.get("start", value.get("from"))
        end = value.get("end", value.get("to", start))
        if not start or not end:
            raise ValueError(f"range needs start and end: {value!r}")
        return parse_iso_date(str(start)), parse_iso_date(str(end))
    raise ValueError(f"invalid date range: {value!r}")


def coverage_from_scope(value) -> Coverage:
    if value is None:
        return Coverage()
    if isinstance(value, (str, dict)):
        value = [value]
    intervals = []
    for item in value:
        start, end = _range_from_value(item)
        if end < start:
            raise ValueError(f"range end before start: {item!r}")
        intervals.append((start, end))
    if not intervals:
        return Coverage()
    points = []
    for start, end in sorted(intervals):
        points.extend((start, end))
    # Reuse the compact interval normaliser rather than materialising dates.
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return Coverage(tuple(merged))


def parse_targets(value) -> Coverage:
    if value is None:
        return Coverage()
    points = []
    for item in _as_list(value):
        text = item.get("date") if isinstance(item, dict) else item
        if isinstance(item, dict) and item.get("start") and item.get("end"):
            start, end = _range_from_value(item)
            points.extend(range(start, end + 1))
        else:
            points.append(parse_iso_date(str(text)))
    return Coverage.from_points(points)


@dataclass
class Signature:
    id: str
    edtf: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data, fallback_id: str | None = None) -> Signature:
        if isinstance(data, str):
            data = {"edtf": data}
        if not isinstance(data, dict):
            raise ValueError(f"invalid signature: {data!r}")
        edtf = data.get("edtf", data.get("label"))
        identifier = str(data.get("id", fallback_id or edtf or "signature"))
        metadata = dict(data.get("metadata") or {})
        return cls(identifier, edtf, metadata)

    def to_json(self) -> dict[str, Any]:
        result: dict[str, Any] = {"id": self.id}
        if self.edtf is not None:
            result["edtf"] = self.edtf
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        return result


@dataclass
class Label:
    id: str
    signature: str
    edtf: str
    approvals: dict[str, int] = field(default_factory=dict)
    revoked_for: tuple[str, ...] = ()
    revoked: bool = False
    original: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data, fallback_id: str | None = None) -> Label:
        if isinstance(data, str):
            data = {"edtf": data}
        if not isinstance(data, dict):
            raise ValueError(f"invalid label: {data!r}")
        edtf = data.get("edtf", data.get("label"))
        signature = data.get("signature", data.get("signature_id"))
        if not edtf:
            raise ValueError(f"label needs an EDTF value: {data!r}")
        if not signature:
            raise ValueError(f"label needs a signature: {data!r}")
        identifier = str(data.get("id", fallback_id or f"{signature}:{edtf}"))
        approvals = {}
        raw_approvals = data.get("approvals") or {}
        if isinstance(raw_approvals, list):
            for index, recipient in enumerate(raw_approvals, start=1):
                approvals[str(recipient)] = index
        elif isinstance(raw_approvals, dict):
            for recipient, order in raw_approvals.items():
                approvals[str(recipient)] = int(order)
        elif raw_approvals:
            raise ValueError(f"invalid approvals: {raw_approvals!r}")
        revoked_for = tuple(str(value) for value in data.get("revoked_for", ()))
        return cls(
            identifier,
            str(signature),
            str(edtf),
            approvals,
            revoked_for,
            bool(data.get("revoked", False)),
            bool(data.get("original", True)),
            dict(data.get("metadata") or {}),
        )

    def to_json(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "signature": self.signature,
            "edtf": self.edtf,
            "original": self.original,
        }
        if self.approvals:
            result["approvals"] = dict(self.approvals)
        if self.revoked_for:
            result["revoked_for"] = list(self.revoked_for)
        if self.revoked:
            result["revoked"] = True
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        return result

    def order_for(self, recipient: str) -> int | None:
        return self.approvals.get(recipient)

    def available_for(self, recipient: str) -> bool:
        return (
            self.original
            and not self.revoked
            and recipient not in self.revoked_for
            and recipient in self.approvals
        )


@dataclass
class RetainedRow:
    recipient: str
    payload: dict[str, Any]
    row_id: str
    label: str | None
    signature: str | None
    edtf: str
    coverage: Coverage
    retired: bool = False

    @classmethod
    def from_json(cls, recipient: str, data, fallback_id: str) -> RetainedRow:
        if isinstance(data, str):
            data = {"edtf": data}
        if not isinstance(data, dict):
            raise ValueError(f"invalid retained row for {recipient}: {data!r}")
        payload = dict(data)
        edtf = data.get("edtf") or data.get("label")
        if not edtf:
            raise ValueError(f"retained row needs edtf: {data!r}")
        normalized = normalize_legacy_text(str(edtf), bool(data.get("old_specs")))
        coverage = expand_edtf(normalized)
        row_id = str(data.get("row_id", data.get("id", fallback_id)))
        return cls(
            recipient,
            payload,
            row_id,
            str(data["label"]) if data.get("label") is not None else None,
            str(data["signature"]) if data.get("signature") is not None else None,
            str(edtf),
            coverage,
            bool(data.get("retired", False)),
        )

    def to_json(self) -> dict[str, Any]:
        return dict(self.payload)

    @property
    def label_id(self) -> str | None:
        return self.label


@dataclass
class Recipient:
    id: str
    scope_ranges: tuple[tuple[int, int], ...] = ()
    targets: Coverage | None = None
    retained: list[RetainedRow] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data, fallback_id: str | None = None) -> Recipient:
        if isinstance(data, str):
            data = {"id": data}
        if not isinstance(data, dict):
            raise ValueError(f"invalid recipient: {data!r}")
        identifier = str(data.get("id", fallback_id))
        if not identifier:
            raise ValueError("recipient needs an id")
        scope_value = data.get("scope", data.get("signed_scope"))
        scope = coverage_from_scope(scope_value)
        targets = parse_targets(data.get("targets")) if data.get("targets") else None
        retained = []
        for index, row in enumerate(
            _as_list(data.get("retained", data.get("retained_rows")))
        ):
            retained.append(
                RetainedRow.from_json(
                    identifier, row, f"{identifier}:retained:{index + 1}"
                )
            )
        return cls(
            identifier,
            scope.intervals,
            targets,
            retained,
            dict(data.get("metadata") or {}),
        )

    def scope(self) -> Coverage:
        return Coverage(self.scope_ranges)

    def target(self) -> Coverage:
        if self.targets is not None:
            return self.targets
        return self.scope()

    def to_json(self) -> dict[str, Any]:
        result: dict[str, Any] = {"id": self.id}
        if self.scope_ranges:
            result["scope"] = [
                {"start": _iso(start), "end": _iso(end)}
                for start, end in self.scope_ranges
            ]
        if self.targets is not None:
            result["targets"] = self.targets.to_json()
        if self.retained:
            result["retained"] = [row.to_json() for row in self.retained]
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        return result


@dataclass
class Catalog:
    archive: tuple[int, int] | None
    signatures: dict[str, Signature]
    labels: dict[str, Label]
    recipients: dict[str, Recipient]
    metadata: dict[str, Any] = field(default_factory=dict)
    version: int = 0

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Catalog:
        if not isinstance(data, dict):
            raise ValueError("catalog must be a JSON object")
        archive = None
        raw_archive = data.get("archive")
        if raw_archive:
            archive = _range_from_value(raw_archive)
        elif data.get("start") and data.get("end"):
            archive = _range_from_value({"start": data["start"], "end": data["end"]})

        signatures: dict[str, Signature] = {}
        raw_signatures = data.get("signatures", [])
        if isinstance(raw_signatures, dict):
            raw_signatures = [
                dict(value, id=key)
                if isinstance(value, dict)
                else {"id": key, "edtf": value}
                for key, value in raw_signatures.items()
            ]
        for index, item in enumerate(_as_list(raw_signatures)):
            signature = Signature.from_json(item, f"signature-{index + 1}")
            if signature.id in signatures:
                raise ValueError(f"duplicate signature id: {signature.id}")
            signatures[signature.id] = signature

        labels: dict[str, Label] = {}
        raw_labels = data.get("labels", [])
        if isinstance(raw_labels, dict):
            raw_labels = [
                dict(value, id=key)
                if isinstance(value, dict)
                else {"id": key, "edtf": value}
                for key, value in raw_labels.items()
            ]
        for index, item in enumerate(_as_list(raw_labels)):
            label = Label.from_json(item, f"label-{index + 1}")
            if label.id in labels:
                raise ValueError(f"duplicate label id: {label.id}")
            labels[label.id] = label

        recipients: dict[str, Recipient] = {}
        raw_recipients = data.get("recipients", [])
        if isinstance(raw_recipients, dict):
            raw_recipients = [
                dict(value, id=key) if isinstance(value, dict) else {"id": key}
                for key, value in raw_recipients.items()
            ]
        for index, item in enumerate(_as_list(raw_recipients)):
            recipient = Recipient.from_json(item, f"recipient-{index + 1}")
            if recipient.id in recipients:
                raise ValueError(f"duplicate recipient id: {recipient.id}")
            recipients[recipient.id] = recipient

        # A recipient-level approved list is the canonical approval order.
        for recipient_id in recipients:
            for item in _as_list(data.get("recipient_approvals", {}).get(recipient_id)):
                label_id = (
                    str(item.get("label")) if isinstance(item, dict) else str(item)
                )
                order = int(
                    item.get(
                        "order",
                        len(
                            _as_list(
                                data.get("recipient_approvals", {}).get(recipient_id)
                            )
                        ),
                    )
                )
                if label_id not in labels:
                    raise ValueError(
                        f"recipient {recipient_id} approves unknown label {label_id}"
                    )
                labels[label_id].approvals[recipient_id] = order
        for recipient_entry in _as_list(raw_recipients):
            if not isinstance(recipient_entry, dict):
                continue
            recipient_id = str(recipient_entry.get("id"))
            approved = recipient_entry.get(
                "approved", recipient_entry.get("approved_labels")
            )
            if not approved:
                continue
            if isinstance(approved, dict):
                entries = [
                    {"label": key, "order": value} for key, value in approved.items()
                ]
            else:
                entries = [
                    {"label": value, "order": index}
                    for index, value in enumerate(approved, start=1)
                ]
            for entry in entries:
                label_id = str(entry["label"])
                if label_id not in labels:
                    raise ValueError(
                        f"recipient {recipient_id} approves unknown label {label_id}"
                    )
                labels[label_id].approvals[recipient_id] = int(entry["order"])

        for label in labels.values():
            if label.signature not in signatures:
                raise ValueError(
                    f"label {label.id} references unknown signature {label.signature}"
                )
            for recipient in label.approvals:
                if recipient not in recipients:
                    raise ValueError(
                        f"label {label.id} approved for unknown recipient {recipient}"
                    )
            try:
                expand_edtf(label.edtf)
            except LabelError as exc:
                raise ValueError(f"label {label.id} cannot be expanded: {exc}") from exc
        for recipient in recipients.values():
            for row in recipient.retained:
                if row.label is not None and row.label not in labels:
                    raise ValueError(
                        f"retained row {row.row_id} references unknown label {row.label}"
                    )
                if row.signature is not None and row.signature not in signatures:
                    raise ValueError(
                        f"retained row {row.row_id} references unknown signature {row.signature}"
                    )

        return cls(
            archive,
            signatures,
            labels,
            recipients,
            dict(data.get("metadata") or {}),
            int(data.get("version", 0)),
        )

    def to_json(self) -> dict[str, Any]:
        result: dict[str, Any] = {"version": self.version}
        if self.archive:
            result["archive"] = {
                "start": _iso(self.archive[0]),
                "end": _iso(self.archive[1]),
            }
        result["signatures"] = [
            signature.to_json() for signature in self.signatures.values()
        ]
        result["labels"] = [label.to_json() for label in self.labels.values()]
        result["recipients"] = [
            recipient.to_json() for recipient in self.recipients.values()
        ]
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        return result


def normalize_legacy_text(text: str, legacy: bool = False) -> str:
    if not legacy:
        return text
    from edtf.convert import old_specs_to_new_specs_expression

    return old_specs_to_new_specs_expression(text)


def _iso(ordinal: int) -> str:
    from edtf.catalog.calendar import from_ordinal

    year, month, day = from_ordinal(ordinal)
    return f"{year:04d}-{month:02d}-{day:02d}"


def validate_year_range(archive) -> None:
    if archive is None:
        return
    start, end = archive
    if start < parse_iso_date(f"{MIN_YEAR:04d}-01-01"):
        raise ValueError("archive starts before supported years")
    if end > parse_iso_date(f"{MAX_YEAR:04d}-12-31"):
        raise ValueError("archive ends after supported years")
