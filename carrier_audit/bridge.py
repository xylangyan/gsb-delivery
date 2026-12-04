"""Cross-check archived status bytes with the native pyserial RFC2217 bridge.

This drives the real :class:`serial.rfc2217.PortManager` (the "native small
bridge") with two doubles:

* :class:`MemorySerial` — an in-memory serial port exposing the CD pin and
  the small surface ``PortManager`` touches;
* :class:`MemoryTransport` — a thread-safe transport capturing every wire
  chunk the bridge writes.

Client command frames (mask changes and forced modem-state queries) are
encoded by the real :class:`serial.rfc2217.Serial` encoder through a
capturing socket, then fed back through ``PortManager.filter``. Captured
server frames are additionally decoded by the real client subnegotiation
parser. No network or hardware is involved.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Optional, Sequence

import serial.rfc2217 as rfc

from .model import Window
from .protocol import extract_subnegotiations, status_payloads


class MemorySerial:
    """In-memory serial port with a scriptable CD pin level."""

    def __init__(self, cd: int = 0) -> None:
        self._cd = bool(cd)
        self.cts = False
        self.dsr = False
        self.ri = False
        self.baudrate = 9600
        self.bytesize = 8
        self.parity = "N"
        self.stopbits = 1
        self.xonxoff = False
        self.rtscts = False
        self.break_condition = False
        self.dtr = False
        self.rts = False
        self.reset_input_buffer_calls = 0
        self.reset_output_buffer_calls = 0
        self.written: list[bytes] = []

    @property
    def cd(self) -> bool:
        return self._cd

    @cd.setter
    def cd(self, value: int | bool) -> None:
        self._cd = bool(value)

    def reset_input_buffer(self) -> None:
        self.reset_input_buffer_calls += 1

    def reset_output_buffer(self) -> None:
        self.reset_output_buffer_calls += 1

    def write(self, data: bytes) -> int:
        self.written.append(bytes(data))
        return len(data)


class MemoryTransport:
    """Transport double recording wire chunks and modem reports."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.chunks: list[bytes] = []
        self.modem_reports: list[int] = []

    def write(self, data: bytes) -> int:
        payload = bytes(data)
        with self._lock:
            self.chunks.append(payload)
            self.modem_reports.extend(status_payloads(payload))
        return len(payload)

    @property
    def stream(self) -> bytes:
        return b"".join(self.chunks)


class CaptureSocket:
    """Minimal socket double capturing client-encoded frames."""

    def __init__(self) -> None:
        self.sent = bytearray()

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def encode_client_suboption(option: bytes, value: bytes = b"") -> bytes:
    """Encode an RFC2217 subnegotiation with the real client encoder."""
    client = rfc.Serial.__new__(rfc.Serial)
    client._write_lock = threading.Lock()
    socket_double = CaptureSocket()
    client._socket = socket_double
    client.rfc2217_send_subnegotiation(option, value)
    return bytes(socket_double.sent)


def _native_client_decoder(stream: bytes) -> list[int]:
    """Decode captured server blocks with the real client parser."""
    client = rfc.Serial.__new__(rfc.Serial)
    client.logger = None
    client._modemstate = None
    client._modemstate_timeout = rfc.Timeout(-1)
    states: list[int] = []
    for block in extract_subnegotiations(stream):
        client._telnet_process_subnegotiation(block)
        if client._modemstate is not None:
            states.append(client._modemstate)
    return states


@dataclass
class BridgeReplay:
    window_id: str
    per_read_payloads: tuple[Optional[int], ...]
    recorded_payloads: tuple[Optional[int], ...]
    activation_payload: Optional[int]
    captured_window_payloads: list[int]
    client_decoded_states: list[int]
    mismatches: tuple[str, ...]
    ok: bool
    stream: bytes = field(repr=False, default=b"")


def _drain_filter(manager: rfc.PortManager, data: bytes) -> None:
    for _ in manager.filter(data):
        pass


def replay_window(
    window: Window,
    levels_by_read: Sequence[int] | dict[int, int],
    activate: bool = True,
) -> BridgeReplay:
    """Replay ``window`` through the native bridge with a scripted pin process.

    ``levels_by_read`` gives the true CD level at each ``window.reads`` slot
    in order (or a mapping keyed by read index). The returned replay compares
    every emitted status byte with the archived record.
    """
    if isinstance(levels_by_read, dict):
        levels = [levels_by_read.get(index, window.origin_cd) for index in range(len(window.reads))]
    else:
        levels = list(levels_by_read)
    if len(levels) != len(window.reads):
        raise ValueError("levels must provide one CD level per bridge read")

    memory_serial = MemorySerial(cd=window.origin_cd)
    transport = MemoryTransport()
    manager = rfc.PortManager(memory_serial, transport)

    activation_payload: Optional[int] = None
    if activate:
        _drain_filter(manager, rfc.IAC + rfc.WILL + rfc.COM_PORT_OPTION)
        if transport.modem_reports:
            activation_payload = transport.modem_reports[0]

    per_read: list[Optional[int]] = []
    for index, read in enumerate(window.reads):
        if manager.modemstate_mask != read.mask:
            command = encode_client_suboption(rfc.SET_MODEMSTATE_MASK, bytes([read.mask & 0xFF]))
            _drain_filter(manager, command)
        memory_serial.cd = levels[index]
        reports_before = len(transport.modem_reports)
        if read.forced:
            query = encode_client_suboption(rfc.NOTIFY_MODEMSTATE)
            _drain_filter(manager, query)
        else:
            manager.check_modem_lines()
        new_reports = transport.modem_reports[reports_before:]
        per_read.append(new_reports[0] if new_reports else None)

    recorded = tuple(read.recorded_byte for read in window.reads)
    mismatches: list[str] = []
    for index, (actual, expected) in enumerate(zip(per_read, recorded)):
        if actual != expected:
            mismatches.append(
                f"read#{index} t={window.reads[index].t}: native bridge emitted "
                f"{('0x%02x' % actual) if actual is not None else 'silent'}, "
                f"archive records {('0x%02x' % expected) if expected is not None else 'silent'}"
            )
    captured_window = [payload for payload in per_read if payload is not None]
    client_states = _native_client_decoder(transport.stream)
    recorded_window = [payload for payload in recorded if payload is not None]
    if client_states and activation_payload is not None:
        decoded_window = client_states[1:] if client_states and client_states[0] == activation_payload else client_states
    else:
        decoded_window = client_states
    if decoded_window != recorded_window:
        mismatches.append(
            f"native client decoder states {[f'0x{b:02x}' for b in decoded_window]} "
            f"!= archived {[f'0x{b:02x}' for b in recorded_window]}"
        )

    return BridgeReplay(
        window_id=window.case_id,
        per_read_payloads=tuple(per_read),
        recorded_payloads=recorded,
        activation_payload=activation_payload,
        captured_window_payloads=captured_window,
        client_decoded_states=client_states,
        mismatches=tuple(mismatches),
        ok=not mismatches,
        stream=transport.stream,
    )
