"""RFC2217 modem-state semantics used by the carrier reconstruction.

The byte layout and mask bits are taken from the native implementation in
:mod:`serial.rfc2217` so the audit engine reasons about the exact status
bytes the bridge emits:

* high nibble / ``MODEMSTATE_MASK_CD`` (``0x80``): current CD level;
* low nibble / ``MODEMSTATE_MASK_CD_CHANGE`` (``0x08``): CD delta since the
  bridge's previous pin read;
* every reported payload is ``full_state & modemstate_mask``
  (``PortManager.check_modem_lines``), so a change-only mask of ``0x08``
  strips the absolute CD level bit from both notifications and forced
  replies;
* the bridge advances its internal baseline to the current high nibble on
  every read, including reads whose report is suppressed by the mask.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from serial import rfc2217 as rfc

CD_CURRENT_BIT = rfc.MODEMSTATE_MASK_CD          # 0x80
CD_CHANGE_BIT = rfc.MODEMSTATE_MASK_CD_CHANGE     # 0x08
MASK_ZERO = 0x00
MASK_CD_CHANGE_ONLY = rfc.MODEMSTATE_MASK_CD_CHANGE  # 0x08
MASK_ALL_MODEM = 0xFF

SERVER_NOTIFY_MODEMSTATE = rfc.SERVER_NOTIFY_MODEMSTATE  # 0x6b
SET_MODEMSTATE_MASK = rfc.SET_MODEMSTATE_MASK           # 0x0b
NOTIFY_MODEMSTATE = rfc.NOTIFY_MODEMSTATE               # 0x07


def cd_current_byte(level: int) -> int:
    """High-nibble current-state contribution for a CD level (1 = high)."""
    return CD_CURRENT_BIT if level == 1 else 0


def full_modem_byte(level: int, baseline_level: int) -> int:
    """Build the unmasked modem-state byte for one bridge read."""
    state = cd_current_byte(level)
    if level != baseline_level:
        state |= CD_CHANGE_BIT
    return state


@dataclass(frozen=True)
class ReadPrediction:
    """Predicted outcome of one ``check_modem_lines`` call."""

    emitted: bool
    payload: Optional[int]
    new_baseline: int
    full_state: int


def predict_read(level: int, baseline_level: int, mask: int, forced: bool) -> ReadPrediction:
    """Predict the wire result of a native bridge pin read.

    Mirrors ``PortManager.check_modem_lines`` for the CD-only case. The
    baseline is the CD level stored from the previous read (the code keeps
    ``modemstate & 0xf0``).
    """
    full_state = full_modem_byte(level, baseline_level)
    previous_high = cd_current_byte(baseline_level)
    changed_since_last = full_state != previous_high
    if forced:
        emitted = True
    else:
        emitted = changed_since_last and (full_state & mask) != 0
    payload = (full_state & mask) if emitted else None
    return ReadPrediction(
        emitted=emitted,
        payload=payload,
        new_baseline=level,
        full_state=full_state,
    )


def decode_modem_payload(payload: int) -> dict[str, bool]:
    """Decode a recorded SERVER_NOTIFY_MODEMSTATE payload."""
    return {
        "cd_current_high": bool(payload & CD_CURRENT_BIT),
        "cd_change_delta": bool(payload & CD_CHANGE_BIT),
        "raw": payload,
    }


def extract_subnegotiations(stream: bytes) -> list[bytes]:
    """Extract inner RFC2217 subnegotiation blocks from a telnet byte stream.

    Each returned block is the data between ``IAC SB`` and ``IAC SE`` with
    telnet doubling already undone; it starts with ``COM_PORT_OPTION``.
    """
    blocks: list[bytes] = []
    index = 0
    while index < len(stream) - 1:
        if stream[index] == rfc.IAC[0] and stream[index + 1] == rfc.SB[0]:
            end = stream.find(rfc.IAC + rfc.SE, index + 2)
            if end == -1:
                break
            raw = stream[index + 2:end]
            inner = raw.replace(rfc.IAC_DOUBLED, rfc.IAC)
            blocks.append(inner)
            index = end + 2
        else:
            index += 1
    return blocks


def status_payloads(stream: bytes) -> list[int]:
    """Return the modem-state payload bytes carried by a captured stream."""
    payloads: list[int] = []
    for block in extract_subnegotiations(stream):
        if len(block) >= 3 and block[0:1] == rfc.COM_PORT_OPTION and block[1:2] == SERVER_NOTIFY_MODEMSTATE:
            payloads.append(block[2])
    return payloads
