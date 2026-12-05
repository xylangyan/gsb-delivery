# Copyright 2026 PyUSB contributors
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
# 1. Redistributions of source code must retain the above copyright
# notice, this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright
# notice, this list of conditions and the following disclaimer in the
# documentation and/or other materials provided with the distribution.
#
# 3. Neither the name of the copyright holder nor the names of its
# contributors may be used to endorse or promote products derived from
# this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

r"""usb.labelplan - per-connection USB string-label collection plans.

The collection machine registers the day's devices from USB string
descriptors.  Product names are language dependent, while a serial number
must never be borrowed from another connection that happens to share the
same model and bus address: USB addresses are reused after re-enumeration,
so the real connection identity is the bus/port plus the collection-side
connection number, not the address.

This module provides four pieces that work entirely offline against a
simulated descriptor backend:

* :class:`ConnectionRef`, :class:`ReadSheet` and :class:`CollectionWindow`
  describe the inputs: real connection numbers on a bus/port, the original
  descriptor indices (``iProduct``/``iSerialNumber``), the approved
  LANGID order for each read sheet and the descriptors the collection is
  allowed to query.
* :class:`SimulatedDescriptorBackend` serves scripted, internally
  consistent receipts (decoded text, a real language-table buffer, a
  rejection, or a transient rejection followed by a success).  The
  request setup mirrors ``usb.util.get_string`` / ``usb.util.get_langids``
  exactly, including the rule that descriptor index ``0`` is unnamed and
  generates no traffic.
* :func:`build_plan` produces the reviewable per-connection read plan
  (numbered control requests with adaptive branches) and an executable
  :class:`AdaptivePolicy` that chooses the next request from the real
  readback while never exceeding the window's request cap.  Successful
  reads are shared only for the same connection, real language and index.
* :func:`evaluate_prediction` replays the same adaptive plan against every
  complete receipt set in a :class:`PredictionSet` (each scenario is one
  fully paired world) and reports the worst-case number of labels that can
  still be confirmed.  :func:`choose_recommended_plan` picks the retry
  policy that is robust across the prediction sets and spends the fewest
  requests on the equal-coverage alternatives.

The four ways a label can fail to yield a value are kept distinct in the
registration rows: :attr:`Outcome.UNNAMED` (index 0),
:attr:`Outcome.REJECTED` (the receiver refused a control request and the
list may be retried in the same generation),
:attr:`Outcome.NO_LANGUAGE` (the device explicitly offers no LANGID),
:attr:`Outcome.EMPTY` (a string descriptor read back as ``""``) and
:attr:`Outcome.MISSING_EVIDENCE` (only an old voucher/handoff from another
connection is available).  Every verdict preserves the real connection id
and the LANGID actually used.

A real pyusb device can be driven through :class:`PyUSBDescriptorBackend`
using the same plan, so the reviewed requests are the exact control
transfers that would be sent on site.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Protocol, Sequence

# USB standard control request constants (same values as usb.util).
USB_REQ_GET_DESCRIPTOR = 0x06
DESC_TYPE_STRING = 0x03
BM_REQUEST_TYPE_IN_DEVICE = 0x80
MAX_STRING_LENGTH = 254

LANG_EN_US = 0x0409
LANG_JA_JP = 0x0411

__all__ = [
    "Outcome", "SETTLED_OUTCOMES", "is_settled", "format_langid",
    "ConnectionRef", "LabelSpec", "ReadSheet", "DescriptorAllowlist",
    "CollectionWindow", "PolicyConfig",
    "RequestKey", "ControlRequest", "ControlTransferRejected",
    "Receipt", "TextReceipt", "RawReceipt", "RejectionReceipt",
    "DescriptorModel", "DescriptorBackend", "SimulatedDescriptorBackend",
    "Scenario", "make_scenario", "PyUSBDescriptorBackend",
    "build_string_descriptor_buffer", "build_language_table_buffer",
    "decode_langids", "decode_string",
    "VoucherRecord", "Handoff", "VoucherCheck", "VoucherVerification",
    "VoucherRegistry", "ReadCache",
    "PlannedStep", "ReadPlan", "build_outline", "build_plan",
    "RuntimeRequest", "RequestRecord", "LabelVerdict", "RegistrationRow",
    "CollectionReport", "AdaptivePolicy", "run_plan",
    "ScenarioOutcome", "PredictionReport", "evaluate_prediction",
    "PolicyCandidate", "Recommendation", "choose_recommended_plan",
    "canonical_connections", "canonical_window", "canonical_scenarios",
    "canonical_voucher", "run_canonical_demo", "main",
    "USB_REQ_GET_DESCRIPTOR", "DESC_TYPE_STRING",
    "BM_REQUEST_TYPE_IN_DEVICE", "MAX_STRING_LENGTH",
    "LANG_EN_US", "LANG_JA_JP",
]


class Outcome(str, Enum):
    """Final, audit-able state of one label on one real connection."""

    READ = "read"
    EMPTY = "empty_string"
    UNNAMED = "unnamed"
    REJECTED = "rejected"
    NO_LANGUAGE = "no_language"
    MISSING_EVIDENCE = "missing_evidence"
    BUDGET_STOPPED = "budget_stopped"
    NOT_ALLOWED = "not_allowed"
    NOT_ATTEMPTED = "not_attempted"

    @property
    def chinese(self) -> str:
        return _OUTCOME_CN[self]


_OUTCOME_CN = {
    Outcome.READ: "已读到名称",
    Outcome.EMPTY: "读到空字符串",
    Outcome.UNNAMED: "没名(索引0)",
    Outcome.REJECTED: "被拒(可按清单重查)",
    Outcome.NO_LANGUAGE: "设备明确无可提供语言",
    Outcome.MISSING_EVIDENCE: "缺证(仅旧凭单交接)",
    Outcome.BUDGET_STOPPED: "请求上限用尽未读",
    Outcome.NOT_ALLOWED: "描述符不在允许清单",
    Outcome.NOT_ATTEMPTED: "未发起请求",
}

#: Outcomes that give the day's ledger a definitive entry with fresh,
#: connection-bound evidence.  An empty string and an index-0 unnamed
#: descriptor are both definite device answers.
SETTLED_OUTCOMES = (Outcome.READ, Outcome.EMPTY, Outcome.UNNAMED)


def is_settled(status: Outcome) -> bool:
    return status in SETTLED_OUTCOMES


def format_langid(langid: Optional[int]) -> str:
    if langid is None:
        return "-"
    return f"0x{langid:04X}"


# ---------------------------------------------------------------------------
# Input model: connections, sheets, window and descriptor permissions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConnectionRef:
    """A real USB connection claimed at a bus/port.

    ``connection_id`` is the collection-side connection number and is the
    identity that must survive address reuse.  ``address`` is the USB device
    address at claim time and may be identical for two different
    :class:`ConnectionRef` objects (the example claims the same bus/port
    twice with the address reused).
    """

    connection_id: str
    bus: int
    port_path: tuple[int, ...]
    address: Optional[int] = None
    model: Optional[str] = None
    vendor_id: Optional[int] = None
    product_id: Optional[int] = None

    @property
    def port(self) -> Optional[int]:
        return self.port_path[-1] if self.port_path else None

    def same_bus_port(self, other: "ConnectionRef") -> bool:
        return self.bus == other.bus and tuple(self.port_path) == tuple(other.port_path)

    def model_key(self) -> Optional[str]:
        if self.model is not None:
            return self.model
        if self.vendor_id is not None and self.product_id is not None:
            return f"{self.vendor_id:04x}:{self.product_id:04x}"
        return None

    def display(self) -> str:
        port = ".".join(str(p) for p in self.port_path) or "?"
        addr = f" addr={self.address}" if self.address is not None else ""
        model = f" model={self.model}" if self.model else ""
        return f"conn={self.connection_id} bus={self.bus} port={port}{addr}{model}"


@dataclass(frozen=True)
class LabelSpec:
    """One tag that must be registered for a connection.

    ``descriptor_index`` is the original device-descriptor string index
    (``iProduct`` / ``iSerialNumber``).  Index ``0`` means the descriptor
    field is absent: pyusb's ``get_string`` returns ``None`` and issues no
    control transfer, so the planner records :attr:`Outcome.UNNAMED` at zero
    request cost.
    """

    name: str
    descriptor_index: int
    required: bool = True


@dataclass(frozen=True)
class ReadSheet:
    """One front-desk product/serial read sheet for one connection.

    ``language_order`` is the approved LANGID priority for this sheet; the
    planner walks it in order and keeps the first language that really
    returns a readable descriptor.  Different sheets for the same bus/port
    may carry different orders (the worked example uses ``0x0409``-first for
    the first claim and ``0x0411``-first for the second).
    """

    connection: ConnectionRef
    language_order: tuple[int, ...]
    labels: tuple[LabelSpec, ...]

    def label(self, name: str) -> LabelSpec:
        for label in self.labels:
            if label.name == name:
                return label
        raise KeyError(f"label {name!r} not found on sheet {self.connection.connection_id}")


@dataclass(frozen=True)
class DescriptorAllowlist:
    """Which descriptors the collection is authorised to query.

    ``language_table`` guards the string-descriptor-zero LANGID fetch.
    ``string_indices`` is the set of non-zero string indices that may be
    read; ``None`` means every index referenced by the window is allowed.
    """

    language_table: bool = True
    string_indices: Optional[frozenset[int]] = None

    def permits_language_table(self) -> bool:
        return self.language_table

    def permits_string_index(self, index: int) -> bool:
        if index == 0:
            return False
        if self.string_indices is None:
            return True
        return index in self.string_indices


@dataclass(frozen=True)
class CollectionWindow:
    """One field window: request cap plus the tags that must be delivered."""

    sheets: tuple[ReadSheet, ...]
    budget: int
    allowlist: DescriptorAllowlist = field(default_factory=DescriptorAllowlist)
    name: str = "field-window"

    def __post_init__(self) -> None:
        if self.budget < 0:
            raise ValueError("request budget must be non-negative")
        ids = [sheet.connection.connection_id for sheet in self.sheets]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate connection ids in window: {ids}")

    def sheet_for(self, connection_id: str) -> ReadSheet:
        for sheet in self.sheets:
            if sheet.connection.connection_id == connection_id:
                return sheet
        raise KeyError(f"unknown connection id {connection_id!r}")

    @property
    def required_labels(self) -> tuple[tuple[str, LabelSpec], ...]:
        out: list[tuple[str, LabelSpec]] = []
        for sheet in self.sheets:
            for label in sheet.labels:
                if label.required:
                    out.append((sheet.connection.connection_id, label))
        return tuple(out)


@dataclass(frozen=True)
class PolicyConfig:
    """Tuning knobs for the adaptive read policy.

    ``language_max_attempts`` counts the initial language-table request plus
    same-generation retries after a rejection (the worked example needs two
    attempts: one rejection, then the authorised retry confirms the table).
    ``string_max_attempts`` is the number of attempts for one
    ``(connection, index, language)`` key before the policy moves to the next
    approved language.
    """

    language_max_attempts: int = 2
    string_max_attempts: int = 1

    def __post_init__(self) -> None:
        if self.language_max_attempts < 1:
            raise ValueError("language_max_attempts must be >= 1")
        if self.string_max_attempts < 1:
            raise ValueError("string_max_attempts must be >= 1")


# ---------------------------------------------------------------------------
# Control requests and descriptor codec (mirrors usb.util exactly)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequestKey:
    """Logical identity of a control request.

    ``index == 0`` with ``langid == 0`` is the string-descriptor-zero
    language table.  Otherwise ``index`` is the string descriptor index and
    ``langid`` the real language requested.
    """

    connection_id: str
    index: int = 0
    langid: int = 0

    @property
    def is_language_table(self) -> bool:
        return self.index == 0

    def short(self) -> str:
        if self.is_language_table:
            return f"{self.connection_id}:LANG0"
        return f"{self.connection_id}:STR idx={self.index} lang={format_langid(self.langid)}"


@dataclass(frozen=True)
class ControlRequest:
    """A GET_DESCRIPTOR(STRING) control transfer in pyusb field layout."""

    key: RequestKey
    bmRequestType: int = BM_REQUEST_TYPE_IN_DEVICE
    bRequest: int = USB_REQ_GET_DESCRIPTOR
    wLength: int = MAX_STRING_LENGTH

    @property
    def wValue(self) -> int:
        return (DESC_TYPE_STRING << 8) | (self.key.index & 0xFF)

    @property
    def wIndex(self) -> int:
        return self.key.langid & 0xFFFF

    def setup_tuple(self) -> tuple[int, int, int, int, int]:
        return (self.bmRequestType, self.bRequest, self.wValue, self.wIndex, self.wLength)

    def describe(self) -> str:
        kind = "语言表(STRING idx=0)" if self.key.is_language_table else (
            f"字符串 idx={self.key.index} 语言={format_langid(self.key.langid)}")
        return (
            f"GET_DESCRIPTOR {kind} on {self.key.connection_id} "
            f"[bmRequestType=0x{self.bmRequestType:02X} bRequest=0x{self.bRequest:02X} "
            f"wValue=0x{self.wValue:04X} wIndex=0x{self.wIndex:04X} wLength={self.wLength}]"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.key.connection_id,
            "target": "language_table" if self.key.is_language_table else "string",
            "descriptor_index": self.key.index,
            "langid": self.key.langid,
            "langid_hex": format_langid(self.key.langid),
            "bmRequestType": f"0x{self.bmRequestType:02X}",
            "bRequest": f"0x{self.bRequest:02X}",
            "wValue": f"0x{self.wValue:04X}",
            "wIndex": f"0x{self.wIndex:04X}",
            "wLength": self.wLength,
        }


class ControlTransferRejected(Exception):
    """Raised by a backend when a control transfer is refused/stalled.

    This is the "source receiver rejection" outcome.  It is distinct from a
    successful language-table read that happens to be empty (the device
    explicitly has no languages).
    """

    def __init__(self, message: str, code: Optional[int] = None,
                 request: Optional[ControlRequest] = None) -> None:
        super().__init__(message)
        self.code = code
        self.request = request


def build_string_descriptor_buffer(text: str) -> bytes:
    """Encode ``text`` as a USB string descriptor (header + UTF-16-LE)."""
    payload = text.encode("utf-16-le")
    length = 2 + len(payload)
    if length > 255:
        raise ValueError("string descriptor too long for one byte bLength")
    return bytes((length, DESC_TYPE_STRING)) + payload


def build_language_table_buffer(langids: Sequence[int]) -> bytes:
    """Encode LANGIDs as the string-descriptor-zero array expected by pyusb."""
    entries = [int(langid) & 0xFFFF for langid in langids]
    payload = b"".join(bytes((langid & 0xFF, (langid >> 8) & 0xFF)) for langid in entries)
    length = 2 + len(payload)
    return bytes((length, DESC_TYPE_STRING)) + payload


def decode_langids(buffer: bytes) -> tuple[int, ...]:
    """Parse a string-descriptor-zero buffer exactly like ``usb.util.get_langids``."""
    if len(buffer) < 4 or buffer[0] < 4 or buffer[0] & 1 != 0:
        return ()
    return tuple(
        low + (high << 8)
        for low, high in zip(buffer[2:buffer[0]:2], buffer[3:buffer[0]:2])
    )


def decode_string(buffer: bytes) -> str:
    """Decode a string descriptor buffer exactly like ``usb.util.get_string``."""
    blen = buffer[0] & 0xFE
    return bytes(buffer[2:blen]).decode("utf-16-le")


# ---------------------------------------------------------------------------
# Simulated descriptor backend and paired receipt scenarios
# ---------------------------------------------------------------------------


class Receipt:
    """A predicted/scripted response for one :class:`RequestKey`."""


@dataclass(frozen=True)
class TextReceipt(Receipt):
    """A successful string read; ``text == ""`` is the explicit empty string."""

    text: str


@dataclass(frozen=True)
class RawReceipt(Receipt):
    """A successful transfer returning a raw descriptor buffer."""

    data: bytes


@dataclass(frozen=True)
class RejectionReceipt(Receipt):
    """A refused control transfer (STALL/pipe/error)."""

    reason: str = "control transfer rejected"
    code: Optional[int] = None


ReceiptScript = Sequence[Receipt]
ResponseScript = Receipt | ReceiptScript


@dataclass
class DescriptorModel:
    """Complete descriptor behaviour of one real connection in a world.

    ``language_table`` is usually a :class:`RawReceipt` built with
    :func:`build_language_table_buffer`; it may also be a script (e.g. one
    rejection followed by the confirmed table).  ``strings`` maps
    ``(descriptor_index, langid)`` to a receipt or script.
    """

    connection: ConnectionRef
    language_table: ResponseScript
    strings: Mapping[tuple[int, int], ResponseScript] = field(default_factory=dict)
    present: bool = True

    def response_for(self, key: RequestKey) -> ResponseScript:
        if key.is_language_table:
            return self.language_table
        return self.strings.get(
            (key.index, key.langid),
            RejectionReceipt(
                f"no string descriptor idx={key.index} lang={format_langid(key.langid)}",
                code=-9,
            ),
        )


class DescriptorBackend(Protocol):
    """Minimal backend interface consumed by the planner/executor."""

    def transfer(self, request: ControlRequest) -> bytes:
        """Return the descriptor buffer, or raise ControlTransferRejected."""
        ...


class SimulatedDescriptorBackend:
    """In-memory descriptor backend that replays scripted complete worlds.

    Each :class:`RequestKey` keeps its own attempt cursor, so a script such as
    ``[RejectionReceipt, RawReceipt(table)]`` faithfully reproduces "first
    language-table fetch rejected, the authorised retry confirms the real
    table".  Cursors belong to the backend instance, which is why
    :func:`evaluate_prediction` builds a fresh backend per scenario: receipts
    from different prediction sets are never mixed.
    """

    def __init__(self, models: Optional[Mapping[str, DescriptorModel]] = None,
                 name: str = "simulated-descriptor-backend") -> None:
        self.name = name
        self.models: dict[str, DescriptorModel] = dict(models or {})
        self.raw_log: list[tuple[ControlRequest, Any]] = []
        self._cursors: dict[RequestKey, int] = {}

    def add_model(self, model: DescriptorModel) -> None:
        self.models[model.connection.connection_id] = model

    def _next_receipt(self, key: RequestKey, script: ResponseScript) -> Receipt:
        if isinstance(script, Receipt):
            return script
        if len(script) == 0:
            return RejectionReceipt("empty receipt script", code=-1)
        cursor = self._cursors.get(key, 0)
        index = min(cursor, len(script) - 1)
        self._cursors[key] = cursor + 1
        return script[index]

    def transfer(self, request: ControlRequest) -> bytes:
        key = request.key
        model = self.models.get(key.connection_id)
        if model is None or not model.present:
            rejection = ControlTransferRejected(
                f"connection {key.connection_id!r} is not present on the simulated bus",
                code=-19,
                request=request,
            )
            self.raw_log.append((request, rejection))
            raise rejection
        receipt = self._next_receipt(key, model.response_for(key))
        if isinstance(receipt, RejectionReceipt):
            error = ControlTransferRejected(receipt.reason, code=receipt.code, request=request)
            self.raw_log.append((request, error))
            raise error
        if isinstance(receipt, RawReceipt):
            data = bytes(receipt.data)
        elif isinstance(receipt, TextReceipt):
            data = build_string_descriptor_buffer(receipt.text)
        else:  # pragma: no cover - defensive
            raise ControlTransferRejected(f"unknown receipt type {type(receipt)!r}", request=request)
        self.raw_log.append((request, data))
        return data


@dataclass(frozen=True)
class Scenario:
    """One finite, complete and internally paired driver receipt set.

    The whole ``world`` is one prediction set: every request the plan may
    issue is answered from the same consistent descriptor world.  Scenarios
    are replayed independently; responses are never paired across scenarios.
    """

    name: str
    world: Mapping[str, DescriptorModel]
    note: str = ""

    def backend(self) -> SimulatedDescriptorBackend:
        return SimulatedDescriptorBackend(self.world, name=f"scenario:{self.name}")


def make_scenario(name: str, models: Sequence[DescriptorModel], note: str = "") -> Scenario:
    return Scenario(name=name, world={model.connection.connection_id: model for model in models}, note=note)


class PyUSBDescriptorBackend:
    """Adapter that drives the same plan through real pyusb ``Device`` objects.

    Maps a connection id to a ``usb.core.Device``.  The transfer layout is
    identical to :func:`usb.util.get_string` / :func:`usb.util.get_langids`;
    ``usb.core.USBError`` is translated into
    :class:`ControlTransferRejected` so the planner's retry/branch logic is
    backend agnostic.
    """

    def __init__(self, devices: Mapping[str, Any], name: str = "pyusb-backend") -> None:
        self.devices = dict(devices)
        self.name = name
        self.raw_log: list[tuple[ControlRequest, Any]] = []

    def transfer(self, request: ControlRequest) -> bytes:
        try:
            device = self.devices[request.key.connection_id]
        except KeyError as exc:
            raise ControlTransferRejected(
                f"no pyusb device mapped for connection {request.key.connection_id!r}",
                request=request,
            ) from exc
        try:
            buffer = device.ctrl_transfer(
                request.bmRequestType,
                request.bRequest,
                request.wValue,
                request.wIndex,
                request.wLength,
            )
        except Exception as exc:  # usb.core.USBError on hardware/backend failure
            code = getattr(exc, "backend_error_code", None) or getattr(exc, "errno", None)
            rejection = ControlTransferRejected(str(exc), code=code, request=request)
            self.raw_log.append((request, rejection))
            raise rejection from exc
        data = bytes(buffer)
        self.raw_log.append((request, data))
        return data


# ---------------------------------------------------------------------------
# Old vouchers (交接凭单) and source verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VoucherRecord:
    """A previously collected registration used only as a handoff voucher.

    A voucher is bound to the connection that produced it.  It may be shown
    for handoff when a later claim reuses the same bus/port/model, but it is
    never evidence for the new connection and never feeds its label values.
    """

    voucher_id: str
    connection_id: str
    bus: int
    port_path: tuple[int, ...]
    descriptor_indices: Mapping[str, int]
    readings: Mapping[str, Mapping[int, str]]
    preferred_languages: Mapping[str, int]
    address: Optional[int] = None
    model: Optional[str] = None
    recorded_at: Optional[str] = None
    generation: str = "previous-claim"
    source_present: bool = True


@dataclass(frozen=True)
class Handoff:
    """An old voucher displayed alongside a connection that lacks fresh proof."""

    voucher: VoucherRecord
    same_bus_port: bool
    same_model: bool
    note: str = (
        "同一总线/端口(且同型号)的旧登记，仅作交接显示；"
        "地址复用不等于同一真实连接，不能把旧值搬给本次连接"
    )

    def displayed_value(self, label_name: str) -> Optional[str]:
        languages = self.voucher.readings.get(label_name, {})
        preferred = self.voucher.preferred_languages.get(label_name)
        if preferred is not None and preferred in languages:
            return languages[preferred]
        if languages:
            return next(iter(languages.values()))
        return None

    def displayed_language(self, label_name: str) -> Optional[int]:
        preferred = self.voucher.preferred_languages.get(label_name)
        if preferred is not None:
            return preferred
        languages = self.voucher.readings.get(label_name, {})
        return next(iter(languages), None)


@dataclass(frozen=True)
class VoucherCheck:
    voucher_id: str
    tag: str
    langid: int
    expected: str
    actual: Optional[str]
    matched: bool
    error: Optional[str] = None


@dataclass(frozen=True)
class VoucherVerification:
    voucher_id: str
    source_connection_id: str
    source_present: bool
    checks: tuple[VoucherCheck, ...]

    @property
    def verified(self) -> bool:
        return self.source_present and bool(self.checks) and all(check.matched for check in self.checks)


class VoucherRegistry:
    """Collection of old registration vouchers with handoff lookup."""

    def __init__(self, vouchers: Sequence[VoucherRecord] = ()) -> None:
        self._vouchers: list[VoucherRecord] = list(vouchers)

    def add(self, voucher: VoucherRecord) -> None:
        self._vouchers.append(voucher)

    def all(self) -> tuple[VoucherRecord, ...]:
        return tuple(self._vouchers)

    def handoff_for(self, connection: ConnectionRef) -> Optional[Handoff]:
        """Return the newest voucher from a DIFFERENT connection at same port."""
        chosen: Optional[VoucherRecord] = None
        for voucher in self._vouchers:
            if voucher.connection_id == connection.connection_id:
                continue
            if voucher.bus != connection.bus or tuple(voucher.port_path) != tuple(connection.port_path):
                continue
            same_model = True
            if connection.model and voucher.model:
                same_model = connection.model == voucher.model
            if not same_model:
                continue
            chosen = voucher  # later entries win (newest registered)
        if chosen is None:
            return None
        return Handoff(
            voucher=chosen,
            same_bus_port=connection.same_bus_port(
                ConnectionRef(chosen.connection_id, chosen.bus, tuple(chosen.port_path),
                              address=chosen.address, model=chosen.model)
            ),
            same_model=connection.model is None or chosen.model is None
            or connection.model == chosen.model,
        )

    def verify_against_source(self, voucher: VoucherRecord,
                              backend: DescriptorBackend) -> VoucherVerification:
        """Re-read the still-present source connection to check an old voucher.

        This verifies the voucher against ITS OWN source connection only; the
        result never transfers a value to another (address-reused) connection.
        """
        checks: list[VoucherCheck] = []
        source_present = voucher.source_present
        for tag, index in voucher.descriptor_indices.items():
            if index == 0:
                continue
            for langid, expected in voucher.readings.get(tag, {}).items():
                request = ControlRequest(RequestKey(voucher.connection_id, index, langid))
                try:
                    data = backend.transfer(request)
                    actual = decode_string(data)
                    error = None
                except ControlTransferRejected as exc:
                    actual = None
                    error = str(exc)
                    source_present = False if "not present" in str(exc) else source_present
                checks.append(VoucherCheck(
                    voucher_id=voucher.voucher_id,
                    tag=tag,
                    langid=langid,
                    expected=expected,
                    actual=actual,
                    matched=error is None and actual == expected,
                    error=error,
                ))
        return VoucherVerification(
            voucher_id=voucher.voucher_id,
            source_connection_id=voucher.connection_id,
            source_present=source_present,
            checks=tuple(checks),
        )


# ---------------------------------------------------------------------------
# Read cache shared only within one real connection + language + index
# ---------------------------------------------------------------------------


class ReadCache:
    """Successful reads keyed by ``(connection_id, index, langid)``.

    A successful read may be shared by several plan items for the same real
    connection, real language and index.  The connection id is part of the
    key, so a value from an address-reused sibling connection can never be
    served from this cache.
    """

    def __init__(self) -> None:
        self._values: dict[tuple[str, int, int], str] = {}
        self.shared_hits = 0

    def get(self, connection_id: str, index: int, langid: int) -> Optional[str]:
        key = (connection_id, index, langid)
        if key in self._values:
            self.shared_hits += 1
            return self._values[key]
        return None

    def put(self, connection_id: str, index: int, langid: int, text: str) -> None:
        self._values[(connection_id, index, langid)] = text

    def keys(self) -> tuple[tuple[str, int, int], ...]:
        return tuple(self._values)


# ---------------------------------------------------------------------------
# Plan artifact (reviewable outline) and runtime records/reports
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedStep:
    """One row of the static, human-reviewable read plan."""

    step_id: str
    connection_id: str
    role: str  # unnamed | language_table | string_read | not_allowed
    branch: str
    request: Optional[ControlRequest] = None
    label_name: Optional[str] = None
    candidate_position: int = 0

    def render(self) -> str:
        if self.role == "unnamed":
            return f"  {self.step_id} [{self.connection_id}] {self.label_name}: 索引0 -> 无名，不发请求 ({self.branch})"
        if self.role == "not_allowed":
            return f"  {self.step_id} [{self.connection_id}] {self.label_name}: 拒绝查询 ({self.branch})"
        assert self.request is not None
        target = self.request.describe()
        tag = f" tag={self.label_name}" if self.label_name else ""
        return f"  {self.step_id} [{self.connection_id}] {self.role}{tag} #{self.candidate_position + 1}: {target}\n        分支: {self.branch}"


@dataclass(frozen=True)
class ReadPlan:
    """The reviewable plan plus the adaptive policy configuration."""

    window: CollectionWindow
    config: PolicyConfig
    outline: tuple[PlannedStep, ...]

    def render(self) -> str:
        lines = [f"读名计划窗口: {self.window.name}  请求上限={self.window.budget}",
                 f"策略: 语言表最多尝试 {self.config.language_max_attempts} 次"
                 f"(首次+同代重查), 单语言字符串最多 {self.config.string_max_attempts} 次"]
        current: Optional[str] = None
        for step in self.outline:
            if step.connection_id != current:
                sheet = self.window.sheet_for(step.connection_id)
                order = ", ".join(format_langid(lang) for lang in sheet.language_order)
                conn = sheet.connection.display()
                lines.append(f"\n连接 {conn}")
                lines.append(f"  批准语言先后: {order}")
                current = step.connection_id
            lines.append(step.render())
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window.name,
            "budget": self.window.budget,
            "config": {
                "language_max_attempts": self.config.language_max_attempts,
                "string_max_attempts": self.config.string_max_attempts,
            },
            "steps": [
                {
                    "step_id": step.step_id,
                    "connection_id": step.connection_id,
                    "role": step.role,
                    "label": step.label_name,
                    "candidate_position": step.candidate_position,
                    "branch": step.branch,
                    "request": step.request.to_dict() if step.request else None,
                }
                for step in self.outline
            ],
        }


def build_outline(window: CollectionWindow, config: PolicyConfig) -> tuple[PlannedStep, ...]:
    steps: list[PlannedStep] = []
    counter = 0

    def next_id() -> str:
        nonlocal counter
        counter += 1
        return f"R{counter:02d}"

    for sheet in window.sheets:
        cid = sheet.connection.connection_id
        for label in sheet.labels:
            if label.descriptor_index == 0:
                steps.append(PlannedStep(
                    step_id=next_id(), connection_id=cid, role="unnamed",
                    label_name=label.name,
                    branch="按原库 usb.util.get_string 语义，索引0直接返回 None 且不产生请求",
                ))
        if window.allowlist.permits_language_table():
            steps.append(PlannedStep(
                step_id=next_id(), connection_id=cid, role="language_table",
                request=ControlRequest(RequestKey(cid, 0, 0)),
                branch=(
                    f"成功→以真实语言表配套后续请求；被拒→按批准清单在同一代重查，"
                    f"语言表键最多 {config.language_max_attempts} 次；成功但为空→该连接非零索引标签记 NO_LANGUAGE"
                ),
            ))
        else:
            steps.append(PlannedStep(
                step_id=next_id(), connection_id=cid, role="not_allowed",
                label_name="<language_table>",
                branch="允许清单禁止查询字符串索引0，跳过语言表，直接按批准语言顺序试探",
            ))
        for label in sheet.labels:
            index = label.descriptor_index
            if index == 0:
                continue
            if not window.allowlist.permits_string_index(index):
                steps.append(PlannedStep(
                    step_id=next_id(), connection_id=cid, role="not_allowed",
                    label_name=label.name,
                    branch=f"描述符索引 {index} 不在允许查询清单内，不发请求，记 NOT_ALLOWED",
                ))
                continue
            last_position = len(sheet.language_order) - 1
            for position, langid in enumerate(sheet.language_order):
                if position < last_position:
                    branch = (
                        "成功(读到非空或空串)即确认该标签并停止本语言链；"
                        "被拒则按清单改用下一批准语言；若该语言不在已确认真实语言表中则跳过不发请求"
                    )
                else:
                    branch = "链上最后一个批准语言；仍被拒则该标签记 REJECTED，可在同一代按清单重查"
                steps.append(PlannedStep(
                    step_id=next_id(), connection_id=cid, role="string_read",
                    request=ControlRequest(RequestKey(cid, index, langid)),
                    label_name=label.name, candidate_position=position, branch=branch,
                ))
    return tuple(steps)


def build_plan(window: CollectionWindow, config: Optional[PolicyConfig] = None) -> ReadPlan:
    config = config or PolicyConfig()
    return ReadPlan(window=window, config=config, outline=build_outline(window, config))


@dataclass
class RuntimeRequest:
    request: ControlRequest
    role: str
    attempt: int
    label_name: Optional[str] = None
    langid: Optional[int] = None


@dataclass
class RequestRecord:
    seq: int
    request: ControlRequest
    attempt: int
    role: str
    outcome: Outcome
    summary: str
    decoded: Any = None
    error_code: Optional[int] = None

    def render(self) -> str:
        target = self.request.key.short()
        decoded = ""
        if isinstance(self.decoded, str):
            shown = self.decoded if self.decoded != "" else '""'
            decoded = f" -> {Outcome.EMPTY.chinese if self.outcome is Outcome.EMPTY else '读到'} {shown!r}"
        elif isinstance(self.decoded, tuple):
            decoded = " -> 语言表 [" + ", ".join(format_langid(x) for x in self.decoded) + "]"
        error = f" (code={self.error_code})" if self.error_code is not None else ""
        return f"  #{self.seq:02d} attempt={self.attempt} {self.role} {target} => {self.outcome.value}{error}{decoded} | {self.summary}"


@dataclass
class LabelVerdict:
    name: str
    connection_id: str
    descriptor_index: int
    status: Outcome
    value: Optional[str] = None
    langid: Optional[int] = None
    language_order: tuple[int, ...] = ()
    request_seqs: tuple[int, ...] = ()
    message: str = ""
    shared: bool = False

    def render(self) -> str:
        lang = format_langid(self.langid) if self.langid is not None else "-"
        if self.status is Outcome.READ:
            value = repr(self.value)
        elif self.status is Outcome.EMPTY:
            value = '""'
        elif self.status is Outcome.UNNAMED:
            value = "<无名>"
        else:
            value = "-"
        shared = " [缓存共用]" if self.shared else ""
        return (
            f"  [{self.connection_id}] {self.name} idx={self.descriptor_index} "
            f"lang={lang} -> {self.status.chinese} {value}{shared} "
            f"requests={list(self.request_seqs)} {self.message}"
        )


@dataclass
class RegistrationRow:
    """One ledger row: fresh verdict plus any old-voucher handoff."""

    connection: ConnectionRef
    label: LabelSpec
    verdict: LabelVerdict
    handoff: Optional[Handoff] = None

    @property
    def ledger_status(self) -> Outcome:
        if is_settled(self.verdict.status):
            return self.verdict.status
        # A refusal or a budget stop leaves no fresh proof for this
        # connection; when an old voucher exists the day's ledger can only
        # show that handoff -> 缺证.  Definitive device answers such as
        # NO_LANGUAGE / NOT_ALLOWED keep their own precise status.
        if self.verdict.status in (Outcome.REJECTED, Outcome.BUDGET_STOPPED,
                                   Outcome.NOT_ATTEMPTED) and self.handoff is not None:
            return Outcome.MISSING_EVIDENCE
        return self.verdict.status

    @property
    def displayed_value(self) -> Optional[str]:
        if self.verdict.status is Outcome.READ:
            return self.verdict.value
        if self.verdict.status is Outcome.EMPTY:
            return ""
        if self.handoff is not None:
            return self.handoff.displayed_value(self.label.name)
        return None

    @property
    def displayed_language(self) -> Optional[int]:
        if self.verdict.langid is not None:
            return self.verdict.langid
        if self.handoff is not None:
            return self.handoff.displayed_language(self.label.name)
        return None

    @property
    def evidence_connection_id(self) -> str:
        if is_settled(self.verdict.status):
            return self.connection.connection_id
        if self.handoff is not None:
            return self.handoff.voucher.connection_id
        return self.connection.connection_id


@dataclass
class CollectionReport:
    plan: ReadPlan
    scenario_name: Optional[str]
    records: tuple[RequestRecord, ...]
    verdicts: Mapping[tuple[str, str], LabelVerdict]
    rows: tuple[RegistrationRow, ...]
    vouchers: VoucherRegistry
    requests_used: int
    budget: int
    budget_exhausted: bool
    cache_shared_hits: int = 0

    def rows_for(self, connection_id: str) -> tuple[RegistrationRow, ...]:
        return tuple(row for row in self.rows if row.connection.connection_id == connection_id)

    def status_counts(self, *, required_only: bool = True) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.rows:
            if required_only and not row.label.required:
                continue
            key = row.ledger_status.value
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    def settled_required(self) -> int:
        return sum(
            1 for row in self.rows
            if row.label.required and is_settled(row.verdict.status)
        )

    def named_required(self) -> int:
        return sum(
            1 for row in self.rows
            if row.label.required and row.verdict.status is Outcome.READ
        )

    def missing_evidence_rows(self) -> tuple[RegistrationRow, ...]:
        return tuple(row for row in self.rows if row.ledger_status is Outcome.MISSING_EVIDENCE)

    def render(self) -> str:
        lines: list[str] = []
        title = f"采集结果 (场景={self.scenario_name or 'live'})  请求 {self.requests_used}/{self.budget}"
        lines.append(title)
        lines.append("请求流水（按真实读回驱动）:")
        if self.records:
            lines.extend(record.render() for record in self.records)
        else:
            lines.append("  (无控制请求)")
        lines.append("\n逐连接登记:")
        current: Optional[str] = None
        for row in self.rows:
            cid = row.connection.connection_id
            if cid != current:
                lines.append(f"  -- 连接 {row.connection.display()} --")
                current = cid
            lines.append(row.verdict.render())
            status = row.ledger_status
            if status is Outcome.MISSING_EVIDENCE and row.handoff is not None:
                old_value = row.handoff.displayed_value(row.label.name)
                old_lang = format_langid(row.handoff.displayed_language(row.label.name))
                lines.append(
                    f"      交接旧凭单 {row.handoff.voucher.voucher_id} 来自连接 "
                    f"{row.handoff.voucher.connection_id}(lang={old_lang}, 旧值={old_value!r})："
                    f"仅显示不采纳，本连接记 MISSING_EVIDENCE"
                )
            elif status is not row.verdict.status:
                lines.append(f"      台账状态={status.chinese}")
        lines.append(f"\n台账状态计数(必交标签): {self.status_counts()}")
        lines.append(
            f"可确认(含空串/无名的新鲜证据) {self.settled_required()} 个；"
            f"其中明确名称 {self.named_required()} 个；缺证 {len(self.missing_evidence_rows())} 个"
        )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario_name,
            "requests_used": self.requests_used,
            "budget": self.budget,
            "budget_exhausted": self.budget_exhausted,
            "status_counts": self.status_counts(),
            "settled_required": self.settled_required(),
            "named_required": self.named_required(),
            "requests": [
                {
                    "seq": record.seq,
                    "attempt": record.attempt,
                    "role": record.role,
                    "key": record.request.key.short(),
                    "outcome": record.outcome.value,
                    "summary": record.summary,
                }
                for record in self.records
            ],
            "rows": [
                {
                    "connection_id": row.connection.connection_id,
                    "bus": row.connection.bus,
                    "port_path": list(row.connection.port_path),
                    "address": row.connection.address,
                    "label": row.label.name,
                    "descriptor_index": row.label.descriptor_index,
                    "fresh_status": row.verdict.status.value,
                    "ledger_status": row.ledger_status.value,
                    "value": row.verdict.value if row.verdict.status in (Outcome.READ, Outcome.EMPTY) else row.displayed_value,
                    "fresh_language": row.verdict.langid,
                    "displayed_language": row.displayed_language,
                    "evidence_connection_id": row.evidence_connection_id,
                    "handoff_voucher": row.handoff.voucher.voucher_id if row.handoff else None,
                    "request_seqs": list(row.verdict.request_seqs),
                }
                for row in self.rows
            ],
        }


# ---------------------------------------------------------------------------
# Adaptive policy / executor
# ---------------------------------------------------------------------------


LabelId = tuple[str, str]


class AdaptivePolicy:
    """Stateful scheduler that chooses the next request from readback.

    The scheduling order is deterministic and per sheet declaration order:
    index-0 labels are resolved for free first; then the connection's
    language table is fetched (with same-generation retries after rejection);
    then each label walks its approved LANGID order, skipping languages not
    present in the confirmed real table and advancing after a rejection.
    Every emitted request counts against ``window.budget``; the policy never
    returns a request once the cap is spent.
    """

    def __init__(self, plan: ReadPlan, cache: Optional[ReadCache] = None) -> None:
        self.plan = plan
        self.window = plan.window
        self.config = plan.config
        self.cache = cache or ReadCache()
        self.records: list[RequestRecord] = []
        self.used = 0
        self.key_attempts: dict[RequestKey, int] = {}
        self.lang_status: dict[str, str] = {}
        self.langids: dict[str, tuple[int, ...]] = {}
        self.cursor: dict[LabelId, int] = {}
        self.verdicts: dict[LabelId, LabelVerdict] = {}
        self.label_seqs: dict[LabelId, list[int]] = {}
        self.budget_exhausted = False

    # -- state transitions -------------------------------------------------

    def _finalize(self, label_id: LabelId, sheet: ReadSheet, label: LabelSpec,
                  status: Outcome, value: Optional[str] = None,
                  langid: Optional[int] = None, message: str = "",
                  shared: bool = False) -> None:
        self.verdicts[label_id] = LabelVerdict(
            name=label.name,
            connection_id=sheet.connection.connection_id,
            descriptor_index=label.descriptor_index,
            status=status,
            value=value,
            langid=langid,
            language_order=tuple(sheet.language_order),
            request_seqs=tuple(self.label_seqs.get(label_id, ())),
            message=message,
            shared=shared,
        )

    def _finalize_zero_index(self) -> None:
        for sheet in self.window.sheets:
            cid = sheet.connection.connection_id
            for label in sheet.labels:
                label_id = (cid, label.name)
                if label_id in self.verdicts:
                    continue
                if label.descriptor_index == 0:
                    self._finalize(
                        label_id, sheet, label, Outcome.UNNAMED,
                        message="描述符索引为 0：按原库 usb.util.get_string 语义视为无名，不产生请求",
                    )

    def _emit(self, request: ControlRequest, role: str, *,
               label_name: Optional[str] = None,
               langid: Optional[int] = None) -> RuntimeRequest:
        key = request.key
        attempt = self.key_attempts.get(key, 0) + 1
        self.key_attempts[key] = attempt
        self.used += 1
        return RuntimeRequest(
            request=request,
            role=role,
            attempt=attempt,
            label_name=label_name,
            langid=langid,
        )

    def _candidates(self, sheet: ReadSheet) -> tuple[int, ...]:
        status = self.lang_status.get(sheet.connection.connection_id, "pending")
        approved = tuple(dict.fromkeys(sheet.language_order))
        if status == "ok":
            real = self.langids.get(sheet.connection.connection_id, ())
            filtered = tuple(lang for lang in approved if lang in real)
            if filtered:
                return filtered
            return tuple(real)
        return approved

    def next_request(self) -> Optional[RuntimeRequest]:
        self._finalize_zero_index()
        while True:
            if self.used >= self.window.budget:
                self.budget_exhausted = True
                return None
            made_progress = False
            for sheet in self.window.sheets:
                cid = sheet.connection.connection_id
                lang_state = self.lang_status.get(cid, "pending")

                if lang_state == "pending":
                    if not self.window.allowlist.permits_language_table():
                        self.lang_status[cid] = "disabled"
                        made_progress = True
                        continue
                    key = RequestKey(cid, 0, 0)
                    attempts = self.key_attempts.get(key, 0)
                    if attempts < self.config.language_max_attempts:
                        return self._emit(ControlRequest(key), role="language_table")
                    self.lang_status[cid] = "failed"
                    for label in sheet.labels:
                        label_id = (cid, label.name)
                        if label_id not in self.verdicts and label.descriptor_index != 0:
                            self._finalize(
                                label_id, sheet, label, Outcome.REJECTED,
                                message=(
                                    f"语言表控制请求被拒绝，已按清单在同一代重查 "
                                    f"{attempts} 次（上限 {self.config.language_max_attempts}）仍失败"
                                ),
                            )
                    made_progress = True
                    continue

                if lang_state == "failed":
                    continue

                candidates = self._candidates(sheet)
                for label in sheet.labels:
                    label_id = (cid, label.name)
                    if label_id in self.verdicts:
                        continue
                    index = label.descriptor_index
                    if index == 0:
                        continue
                    if not self.window.allowlist.permits_string_index(index):
                        self._finalize(
                            label_id, sheet, label, Outcome.NOT_ALLOWED,
                            message=f"描述符索引 {index} 不在本次允许查询清单内，不发请求",
                        )
                        made_progress = True
                        continue
                    if lang_state == "empty" or not candidates:
                        self._finalize(
                            label_id, sheet, label, Outcome.NO_LANGUAGE,
                            message=(
                                "语言表读取成功但设备没有提供任何 LANGID（设备明确无可提供语言）"
                                if lang_state == "empty"
                                else "批准语言先后与设备真实语言表没有可配套项"
                            ),
                        )
                        made_progress = True
                        continue

                    cursor = self.cursor.get(label_id, 0)
                    if cursor >= len(candidates):
                        self._finalize(
                            label_id, sheet, label, Outcome.REJECTED,
                            message=(
                                "按批准语言顺序 "
                                + ", ".join(format_langid(lang) for lang in sheet.language_order)
                                + " 逐项请求后均未取得可读描述符"
                            ),
                        )
                        made_progress = True
                        continue

                    langid = candidates[cursor]
                    key = RequestKey(cid, index, langid)
                    cached = self.cache.get(cid, index, langid)
                    if cached is not None:
                        self._finalize(
                            label_id, sheet, label,
                            Outcome.EMPTY if cached == "" else Outcome.READ,
                            value=cached, langid=langid, shared=True,
                            message="复用同一连接、同一真实语言与索引的成功读取",
                        )
                        self.cursor[label_id] = cursor + 1
                        made_progress = True
                        continue

                    attempts = self.key_attempts.get(key, 0)
                    if attempts < self.config.string_max_attempts:
                        return self._emit(
                            ControlRequest(key),
                            role="string_read",
                            label_name=label.name,
                            langid=langid,
                        )
                    self.cursor[label_id] = cursor + 1
                    made_progress = True

            if not made_progress:
                self.budget_exhausted = self.used >= self.window.budget
                return None

    def settle(self, runtime: RuntimeRequest, data: Optional[bytes] = None,
               error: Optional[ControlTransferRejected] = None) -> RequestRecord:
        seq = len(self.records) + 1
        request = runtime.request
        key = request.key
        label_id: Optional[LabelId] = None
        if runtime.label_name is not None:
            label_id = (key.connection_id, runtime.label_name)
            self.label_seqs.setdefault(label_id, []).append(seq)

        if error is not None:
            record = RequestRecord(
                seq=seq, request=request, attempt=runtime.attempt, role=runtime.role,
                outcome=Outcome.REJECTED, summary=str(error), error_code=error.code,
            )
            self.records.append(record)
            return record

        assert data is not None
        if key.is_language_table:
            langids = decode_langids(data)
            self.langids[key.connection_id] = langids
            self.lang_status[key.connection_id] = "empty" if not langids else "ok"
            summary = "语言表 " + (
                "[" + ", ".join(format_langid(lang) for lang in langids) + "]"
                if langids else "(空：设备无可提供语言)"
            )
            record = RequestRecord(
                seq=seq, request=request, attempt=runtime.attempt, role=runtime.role,
                outcome=Outcome.NO_LANGUAGE if not langids else Outcome.READ,
                summary=summary, decoded=langids,
            )
        else:
            text = decode_string(data)
            self.cache.put(key.connection_id, key.index, key.langid, text)
            status = Outcome.EMPTY if text == "" else Outcome.READ
            summary = f"解码字符串 {text!r}" if text else "解码为空字符串"
            record = RequestRecord(
                seq=seq, request=request, attempt=runtime.attempt, role=runtime.role,
                outcome=status, summary=summary, decoded=text,
            )
            if label_id is not None:
                sheet = self.window.sheet_for(key.connection_id)
                label = sheet.label(runtime.label_name)  # type: ignore[arg-type]
                self._finalize(
                    label_id, sheet, label, status, value=text, langid=key.langid,
                    message="按批准语言顺序取得第一个真实可读项",
                )
        self.records.append(record)
        return record

    def build_report(self, scenario_name: Optional[str],
                     vouchers: Optional[VoucherRegistry]) -> CollectionReport:
        registry = vouchers or VoucherRegistry()
        for sheet in self.window.sheets:
            cid = sheet.connection.connection_id
            for label in sheet.labels:
                label_id = (cid, label.name)
                if label_id in self.verdicts:
                    continue
                if label.descriptor_index == 0:
                    status = Outcome.UNNAMED
                    message = "描述符索引为 0：不产生请求，视为无名"
                elif self.used >= self.window.budget:
                    status = Outcome.BUDGET_STOPPED
                    message = f"窗口请求上限 {self.window.budget} 已用尽，该标签未完成读取"
                else:
                    status = Outcome.NOT_ATTEMPTED
                    message = "策略终止时该标签仍未处理"
                self._finalize(label_id, sheet, label, status, message=message)

        rows: list[RegistrationRow] = []
        for sheet in self.window.sheets:
            handoff = registry.handoff_for(sheet.connection)
            for label in sheet.labels:
                verdict = self.verdicts[(sheet.connection.connection_id, label.name)]
                rows.append(RegistrationRow(
                    connection=sheet.connection,
                    label=label,
                    verdict=verdict,
                    handoff=handoff,
                ))
        return CollectionReport(
            plan=self.plan,
            scenario_name=scenario_name,
            records=tuple(self.records),
            verdicts=dict(self.verdicts),
            rows=tuple(rows),
            vouchers=registry,
            requests_used=self.used,
            budget=self.window.budget,
            budget_exhausted=self.budget_exhausted,
            cache_shared_hits=self.cache.shared_hits,
        )


def run_plan(plan: ReadPlan, backend: DescriptorBackend,
             scenario_name: Optional[str] = None,
             vouchers: Optional[VoucherRegistry] = None,
             cache: Optional[ReadCache] = None) -> CollectionReport:
    """Execute the adaptive plan against one backend/world and return the report."""
    policy = AdaptivePolicy(plan, cache=cache)
    while True:
        runtime = policy.next_request()
        if runtime is None:
            break
        try:
            data = backend.transfer(runtime.request)
            policy.settle(runtime, data=data)
        except ControlTransferRejected as exc:
            policy.settle(runtime, error=exc)
    return policy.build_report(scenario_name, vouchers)


# ---------------------------------------------------------------------------
# Prediction-set replay and worst-case guarantee
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScenarioOutcome:
    scenario: Scenario
    report: CollectionReport

    @property
    def requests_used(self) -> int:
        return self.report.requests_used

    @property
    def settled_required(self) -> int:
        return self.report.settled_required()

    @property
    def named_required(self) -> int:
        return self.report.named_required()

    @property
    def feasible(self) -> bool:
        return self.requests_used <= self.report.budget


@dataclass(frozen=True)
class PredictionReport:
    plan: ReadPlan
    outcomes: tuple[ScenarioOutcome, ...]

    @property
    def worst_settled_required(self) -> int:
        return min(outcome.settled_required for outcome in self.outcomes)

    @property
    def worst_named_required(self) -> int:
        return min(outcome.named_required for outcome in self.outcomes)

    @property
    def worst_requests(self) -> int:
        return max(outcome.requests_used for outcome in self.outcomes)

    @property
    def mean_requests(self) -> float:
        return statistics.mean(outcome.requests_used for outcome in self.outcomes)

    @property
    def budget_feasible(self) -> bool:
        return all(outcome.feasible for outcome in self.outcomes)

    def render(self) -> str:
        lines = [
            f"预测回执集合回放: {len(self.outcomes)} 套完整配套回执；"
            f"请求上限={self.plan.window.budget}",
            f"最不利回执下仍可确认必交标签: {self.worst_settled_required} 个"
            f"（其中明确名称 {self.worst_named_required} 个）；"
            f"各场景最多请求 {self.worst_requests} 次，平均 {self.mean_requests:.2f} 次；"
            f"全部满足上限: {self.budget_feasible}",
            "",
            f"  {'场景':<28}{'请求':>4}{'已确认':>6}{'有名':>4}  台账计数",
        ]
        for outcome in self.outcomes:
            counts = outcome.report.status_counts()
            count_text = " ".join(f"{key}={value}" for key, value in counts.items())
            lines.append(
                f"  {outcome.scenario.name:<28}{outcome.requests_used:>4}"
                f"{outcome.settled_required:>6}{outcome.named_required:>4}  {count_text}"
            )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "worst_settled_required": self.worst_settled_required,
            "worst_named_required": self.worst_named_required,
            "worst_requests": self.worst_requests,
            "mean_requests": self.mean_requests,
            "budget_feasible": self.budget_feasible,
            "scenarios": [
                {
                    "name": outcome.scenario.name,
                    "requests_used": outcome.requests_used,
                    "settled_required": outcome.settled_required,
                    "named_required": outcome.named_required,
                    "status_counts": outcome.report.status_counts(),
                }
                for outcome in self.outcomes
            ],
        }


def evaluate_prediction(plan: ReadPlan, scenarios: Sequence[Scenario],
                        vouchers: Optional[VoucherRegistry] = None,
                        cache: Optional[ReadCache] = None) -> PredictionReport:
    """Replay the same adaptive plan against every paired receipt scenario."""
    outcomes: list[ScenarioOutcome] = []
    for scenario in scenarios:
        report = run_plan(
            plan,
            scenario.backend(),
            scenario_name=scenario.name,
            vouchers=vouchers,
            cache=cache,
        )
        outcomes.append(ScenarioOutcome(scenario=scenario, report=report))
    return PredictionReport(plan=plan, outcomes=tuple(outcomes))


@dataclass(frozen=True)
class PolicyCandidate:
    config: PolicyConfig
    plan: ReadPlan
    prediction: PredictionReport
    score: tuple[Any, ...]


@dataclass(frozen=True)
class Recommendation:
    plan: ReadPlan
    prediction: PredictionReport
    candidates: tuple[PolicyCandidate, ...]

    @property
    def worst_confirmed(self) -> int:
        return self.prediction.worst_settled_required


def choose_recommended_plan(window: CollectionWindow, scenarios: Sequence[Scenario],
                           vouchers: Optional[VoucherRegistry] = None,
                           configs: Optional[Sequence[PolicyConfig]] = None) -> Recommendation:
    """Pick the robust policy for the prediction set.

    Lexicographic objective matching the field rule: first maximise the
    worst-case number of deliverable labels under the paired receipts, then
    the worst-case number of explicit names, then the average coverage over
    the prediction sets (the expected field outcome), and finally spend fewer
    requests on the equal-coverage alternatives.  Every candidate is hard
    capped by the window budget.
    """
    if configs is None:
        configs = [PolicyConfig(language_max_attempts=attempts) for attempts in (1, 2, 3)]
    candidates: list[PolicyCandidate] = []
    for config in configs:
        plan = build_plan(window, config)
        prediction = evaluate_prediction(plan, scenarios, vouchers=vouchers)
        mean_settled = statistics.mean(o.settled_required for o in prediction.outcomes)
        score = (
            prediction.budget_feasible,
            prediction.worst_settled_required,
            prediction.worst_named_required,
            mean_settled,
            -prediction.mean_requests,
            -prediction.worst_requests,
        )
        candidates.append(PolicyCandidate(config=config, plan=plan, prediction=prediction, score=score))
    best = max(candidates, key=lambda candidate: candidate.score)
    return Recommendation(plan=best.plan, prediction=best.prediction, candidates=tuple(candidates))


# ---------------------------------------------------------------------------
# Worked example: same bus/port claimed twice with address reuse
# ---------------------------------------------------------------------------


def canonical_connections() -> tuple[ConnectionRef, ConnectionRef]:
    first = ConnectionRef(
        connection_id="C1", bus=1, port_path=(2,), address=5,
        model="GSB-USB-X1", vendor_id=0x1234, product_id=0x5678,
    )
    second = ConnectionRef(
        connection_id="C2", bus=1, port_path=(2,), address=5,
        model="GSB-USB-X1", vendor_id=0x1234, product_id=0x5678,
    )
    return first, second


def canonical_window(budget: int = 8, name: str = "GSB1109-PERSONAL-60053 同一总线口两次领取") -> CollectionWindow:
    first, second = canonical_connections()
    sheets = (
        ReadSheet(
            connection=first,
            language_order=(LANG_EN_US, LANG_JA_JP),
            labels=(LabelSpec("product", 2), LabelSpec("serial", 0)),
        ),
        ReadSheet(
            connection=second,
            language_order=(LANG_JA_JP, LANG_EN_US),
            labels=(LabelSpec("product", 2), LabelSpec("serial", 0)),
        ),
    )
    return CollectionWindow(sheets=sheets, budget=budget, name=name)


def _c1_model() -> DescriptorModel:
    first, _ = canonical_connections()
    return DescriptorModel(
        connection=first,
        language_table=RawReceipt(build_language_table_buffer((LANG_EN_US, LANG_JA_JP))),
        strings={
            (2, LANG_EN_US): TextReceipt("A"),
            (2, LANG_JA_JP): TextReceipt("B"),
        },
    )


def _c2_model_canonical() -> DescriptorModel:
    _, second = canonical_connections()
    return DescriptorModel(
        connection=second,
        language_table=(
            RejectionReceipt("第二次领取先取语言表时遇到一次接收机拒绝(STALL/PIPE)", code=-9),
            RawReceipt(build_language_table_buffer((LANG_JA_JP, LANG_EN_US))),
        ),
        strings={
            (2, LANG_JA_JP): TextReceipt("B2"),
            (2, LANG_EN_US): RejectionReceipt("0x0409 产品描述符在第二次连接上不可读", code=-9),
        },
    )


def _c2_model_smooth() -> DescriptorModel:
    _, second = canonical_connections()
    return DescriptorModel(
        connection=second,
        language_table=RawReceipt(build_language_table_buffer((LANG_JA_JP, LANG_EN_US))),
        strings={
            (2, LANG_JA_JP): TextReceipt("B2"),
            (2, LANG_EN_US): TextReceipt("B2-en"),
        },
    )


def _c2_model_hard_reject() -> DescriptorModel:
    _, second = canonical_connections()
    return DescriptorModel(
        connection=second,
        language_table=(
            RejectionReceipt("语言表请求持续被拒绝", code=-9),
            RejectionReceipt("同代重查仍被拒绝", code=-9),
        ),
        strings={
            (2, LANG_JA_JP): TextReceipt("B2"),
        },
    )


def _c2_model_no_language() -> DescriptorModel:
    _, second = canonical_connections()
    return DescriptorModel(
        connection=second,
        language_table=RawReceipt(build_language_table_buffer(())),
        strings={(2, LANG_JA_JP): TextReceipt("B2")},
    )


def canonical_scenarios() -> tuple[Scenario, ...]:
    return (
        make_scenario(
            "canonical-retry",
            (_c1_model(), _c2_model_canonical()),
            note="第二次领取语言表先被拒一次，授权重查证实真实语言表[0x0411,0x0409]，产品读回 B2",
        ),
        make_scenario(
            "smooth-default",
            (_c1_model(), _c2_model_smooth()),
            note="无拒绝，两套语言表一次成功",
        ),
        make_scenario(
            "hard-reject",
            (_c1_model(), _c2_model_hard_reject()),
            note="第二次连接语言表在同代重查后仍被拒：只能展示 C1 旧登记做交接，C2 标签缺证",
        ),
        make_scenario(
            "device-no-language",
            (_c1_model(), _c2_model_no_language()),
            note="第二次连接语言表成功但为空：设备明确没有可提供语言，与被拒是两种结果",
        ),
    )


def canonical_voucher() -> VoucherRegistry:
    first, _ = canonical_connections()
    voucher = VoucherRecord(
        voucher_id="VOUCHER-20261205-C1-HANDOFF",
        connection_id=first.connection_id,
        bus=first.bus,
        port_path=tuple(first.port_path),
        address=first.address,
        model=first.model,
        descriptor_indices={"product": 2, "serial": 0},
        readings={"product": {LANG_EN_US: "A", LANG_JA_JP: "B"}},
        preferred_languages={"product": LANG_EN_US},
        recorded_at="2026-12-05T18:30:00+08:00",
        generation="first-claim-same-bus-port",
        source_present=True,
    )
    return VoucherRegistry([voucher])


def run_canonical_demo() -> str:
    """Build the worked example, plan, replay all prediction sets and render."""
    window = canonical_window()
    scenarios = canonical_scenarios()
    vouchers = canonical_voucher()
    recommendation = choose_recommended_plan(window, scenarios, vouchers=vouchers)
    plan = recommendation.plan

    canonical = scenarios[0]
    backend = canonical.backend()
    report = run_plan(plan, backend, scenario_name=canonical.name, vouchers=vouchers)

    voucher = vouchers.all()[0]
    verification = vouchers.verify_against_source(voucher, SimulatedDescriptorBackend(
        {model.connection.connection_id: model for model in (_c1_model(),)}
    ))

    sections = [
        "=" * 78,
        "GSB1109-PERSONAL-60053  USB 逐连接读名计划 —— 模拟描述符后端复查",
        "=" * 78,
        plan.render(),
        "",
        "-" * 78,
        "按真实读回执行推荐计划（场景: canonical-retry）",
        "-" * 78,
        report.render(),
        "",
        "-" * 78,
        recommendation.prediction.render(),
        "-" * 78,
        "候选策略对比（按 最不利确认数 > 最不利有名数 > 平均覆盖 > 少请求 选择）:",
    ]
    for candidate in recommendation.candidates:
        pred = candidate.prediction
        sections.append(
            f"  language_max_attempts={candidate.config.language_max_attempts}: "
            f"worst_settled={pred.worst_settled_required} worst_named={pred.worst_named_required} "
            f"mean_requests={pred.mean_requests:.2f} max_requests={pred.worst_requests} "
            f"feasible={pred.budget_feasible} score={candidate.score}"
        )
    sections.extend([
        "",
        "-" * 78,
        "旧凭单复查（源设备 C1 旧版本仍在模拟总线上）",
        "-" * 78,
        f"凭单 {verification.voucher_id} 源连接={verification.source_connection_id} "
        f"源仍在={verification.source_present} 核对通过={verification.verified}",
    ])
    for check in verification.checks:
        sections.append(
            f"  tag={check.tag} lang={format_langid(check.langid)} 凭单值={check.expected!r} "
            f"复查读回={check.actual!r} 匹配={check.matched}"
            + (f" 错误={check.error}" if check.error else "")
        )
    sections.extend([
        "",
        "结论: C1 产品按 0x0409 顺序读到 'A'；C2 不得借用 C1 的 A/B，",
        f"      按 0x0411 顺序并在语言表拒绝后同代重查，确认 C2 产品='B2'@0x0411；",
        f"      最不利回执集合下仍可确认 {recommendation.worst_confirmed}/4 个必交标签"
        f"（hard-reject 中 C2 仅显示 C1 旧登记做交接，台账为缺证）。",
    ])
    return "\n".join(sections)


def main() -> None:
    print(run_canonical_demo())


if __name__ == "__main__":
    main()
