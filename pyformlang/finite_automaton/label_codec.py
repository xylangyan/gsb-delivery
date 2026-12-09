"""Canonical encoding of transition labels for lossless graph archives.

The legacy DOT representation used the single glyph ``ɛ``
(``U+025B LATIN SMALL LETTER OPEN E``) as the human readable rendering of
an :class:`~pyformlang.finite_automaton.Epsilon` transition, whose canonical
value is the string ``"epsilon"``.  The same glyph was also printed on old
tickets and graph files as a genuine literal input letter.  A bare ``ɛ``
edge therefore has two possible readings.

The current writer tags every edge with a ``pyf_sym`` evidence marker that
carries the exact canonical symbol (``"eps"`` for an epsilon transition and
a base64 JSON payload for any :class:`~pyformlang.finite_automaton.Symbol`).
Readers that find the marker recover the exact symbol; readers facing an
unmarked legacy file fall back to the historical registration and record the
edge as display-only evidence.  Such an edge is never silently promoted to a
confirmed literal letter.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Tuple

from .epsilon import Epsilon
from .symbol import Symbol

#: The printed letter "ɛ" (U+025B), used both as a literal symbol and as the
#: legacy display glyph of an epsilon transition.
LITERAL_OPEN_E = "ɛ"

#: Canonical string value of :class:`Epsilon`.
EPSILON_CANONICAL = "epsilon"

#: DOT edge attribute carrying the canonical symbol encoding.
MARKER_ATTR = "pyf_sym"

#: DOT edge attribute carrying a human readable reading tag.
READING_ATTR = "pyf_reading"

#: Format marker written into archive manifests.
ARCHIVE_FORMAT = "gsb1109-label-issuance-v2"
LEGACY_ARCHIVE_FORMAT = "pyformlang-legacy-dot-v1"

_EPS_CODE = "eps"
_SYMBOL_PREFIX = "sym:"


def strip_dot_quotes(value: Any) -> Any:
    """Remove one layer of quotes retained by pydot when parsing DOT attrs."""
    if isinstance(value, str) and len(value) >= 2 \
            and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return value


def encode_symbol(symbol: Any) -> str:
    """Encode an automaton symbol into a DOT-safe canonical code.

    Parameters
    ----------
    symbol : Symbol or Epsilon or Any
        The symbol to encode.  Raw values are treated as ``Symbol`` values.

    Returns
    -------
    code : str
        ``"eps"`` for an epsilon transition, otherwise ``"sym:"`` followed by
        the base64url encoding of the JSON representation of the value.
    """
    if isinstance(symbol, Epsilon):
        return _EPS_CODE
    value = symbol.value if isinstance(symbol, Symbol) else symbol
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(
        payload.encode("utf-8")).decode("ascii")
    return _SYMBOL_PREFIX + encoded


def decode_symbol_code(code: Any) -> Symbol:
    """Decode a code produced by :func:`encode_symbol`."""
    code = strip_dot_quotes(code)
    if not isinstance(code, str):
        raise ValueError("Invalid symbol evidence marker: %r" % (code,))
    if code == _EPS_CODE:
        return Epsilon()
    if code.startswith(_SYMBOL_PREFIX):
        try:
            raw = base64.urlsafe_b64decode(
                code[len(_SYMBOL_PREFIX):].encode("ascii"))
            value = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # pragma: no cover - defensive
            raise ValueError("Cannot decode symbol marker %r" % code) from exc
        return Symbol(value)
    raise ValueError("Unknown symbol evidence marker: %r" % code)


def legacy_symbol_from_label(label: Any) -> Symbol:
    """Decode a bare DOT label using the historical pyformlang registration.

    Under the old reading port, both ``"epsilon"`` and the printed glyph
    ``"ɛ"`` denoted a real epsilon transition.  Every other label is an exact
    :class:`Symbol`.
    """
    if isinstance(label, Symbol):
        return label
    if label == EPSILON_CANONICAL or label == LITERAL_OPEN_E:
        return Epsilon()
    return Symbol(label)


def exact_symbol_from_label(label: Any) -> Symbol:
    """Decode a bare label as an exact literal symbol (new reading port)."""
    if isinstance(label, Symbol):
        return label
    return Symbol(label)


def symbol_from_edge_data(edge_data: dict,
                          legacy_unmarked_glyph: bool = True
                          ) -> Tuple[Symbol, str]:
    """Resolve the symbol of one networkx/DOT edge attribute mapping.

    Returns
    -------
    symbol : Symbol
        The resolved transition symbol (an :class:`Epsilon` for empty moves).
    basis : str
        One of ``"evidence_marker"``, ``"legacy_display"`` or ``"label"``
        describing the provenance of the reading.
    """
    marker = edge_data.get(MARKER_ATTR)
    if marker is not None:
        return decode_symbol_code(marker), "evidence_marker"
    label = edge_data.get("label")
    if label is None:
        raise ValueError("Edge has neither %s marker nor a label"
                         % MARKER_ATTR)
    label = strip_dot_quotes(label)
    if legacy_unmarked_glyph and (
            label == EPSILON_CANONICAL or label == LITERAL_OPEN_E):
        return legacy_symbol_from_label(label), "legacy_display"
    return exact_symbol_from_label(label), "label"


def read_dot_graph(filename: str):
    """Read a DOT file into a :class:`networkx.MultiDiGraph`.

    The graphviz ``dot`` executable is not required: ``pydot`` parses the
    DOT text directly.
    """
    import networkx as nx
    from networkx.drawing.nx_pydot import read_dot
    return read_dot(filename)


def display_label_for(symbol: Any) -> str:
    """Return the human readable DOT display of a symbol.

    Epsilon keeps the historical ``ɛ`` rendering for visual continuity; the
    canonical distinction is carried by the evidence marker.
    """
    if isinstance(symbol, Epsilon):
        return LITERAL_OPEN_E
    value = symbol.value if isinstance(symbol, Symbol) else symbol
    if value == EPSILON_CANONICAL:
        return LITERAL_OPEN_E
    return str(value)
