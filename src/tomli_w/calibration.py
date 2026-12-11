"""Dual-runtime calibrated TOML issuance.

A calibration file must read correctly through two runtimes at once:

* the legacy device, which parses every number as a 64-bit ``float``
  (the ``tomllib`` semantics), and
* the review station, which inspects the original number token as a
  ``decimal.Decimal`` (exact value, exponent, negative zero).

Every issued literal is chosen from an approval list of raw TOML float
tokens, probed through both readers, and the shortest legal literal
(approval order breaking ties) is emitted. When no single document can
satisfy every specification, a :class:`CalibrationError` receipt lists the
exact conflicting specification and the observed reader results instead of
silently producing split files.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from tomli_w._writer import dumps

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from decimal import Decimal
    from typing import Any, IO

_DIGITS = r"[0-9](?:_?[0-9])*"
_INT_PART = r"(?:0|[1-9](?:_?[0-9])*)"
_EXPONENT_PART = rf"[eE][+-]?{_DIGITS}"
_FLOAT_TOKEN_RE = re.compile(
    r"^[+-]?(?:"
    rf"{_INT_PART}\.{_DIGITS}(?:{_EXPONENT_PART})?"
    rf"|{_INT_PART}{_EXPONENT_PART}"
    r")$"
)
_RECORD_VERSION = 1
PathTuple = tuple[str | int, ...]
Relation = tuple[PathTuple, PathTuple, int]
_marker_counter = itertools.count()


class CalibrationError(ValueError):
    """No single TOML document can satisfy all calibrated specifications."""

    def __init__(self, conflicts: tuple[Conflict, ...]):
        self.conflicts = conflicts
        super().__init__("\n".join(_describe_conflict(c) for c in conflicts))


@dataclass(frozen=True)
class FloatToken:
    """A validated TOML float token viewed with ``Decimal`` semantics."""

    literal: str
    value: Decimal
    exponent: int
    is_negative: bool


@dataclass(frozen=True)
class CellSpec:
    """Requirements for one calibrated cell.

    ``value`` is the exact review-station value, ``exponent`` the certified
    common scale that the review station signs, and ``approved`` the raw
    literals that may be emitted. An empty approval list falls back to a
    generated token at the certified scale.
    """

    value: Decimal
    exponent: int
    approved: tuple[str, ...] = ()


SpecMap = Mapping[PathTuple, CellSpec]


@dataclass(frozen=True)
class Readback:
    """Dual-runtime reading evidence for one emitted literal."""

    literal: str
    legacy_value: float
    legacy_is_negative_zero: bool
    review_value: Decimal
    review_exponent: int
    token_exponent: int
    review_is_negative_zero: bool


@dataclass(frozen=True)
class CellResult:
    path: PathTuple
    spec: CellSpec
    readback: Readback


@dataclass(frozen=True)
class Conflict:
    path: PathTuple
    reason: str
    approved: tuple[str, ...]
    observed: tuple[Readback | None, ...]


@dataclass(frozen=True)
class IssuanceReport:
    text: str
    cells: tuple[CellResult, ...]
    changed_paths: frozenset[PathTuple]
    record_path: Path | None


def parse_float_token(literal: str) -> FloatToken | None:
    """Return the Decimal view of a raw token, or ``None`` if the original
    parser does not read it as a TOML float number token."""
    from decimal import Decimal

    if not isinstance(literal, str) or not _FLOAT_TOKEN_RE.match(literal):
        return None
    clean = literal.replace("_", "")
    value = Decimal(clean)
    if not value.is_finite():
        return None
    exponent = int(value.as_tuple().exponent)
    return FloatToken(
        literal=literal,
        value=value,
        exponent=exponent,
        is_negative=clean.startswith("-"),
    )


def observe(literal: str, certified_exponent: int) -> Readback | None:
    """Read one raw literal through both runtimes."""
    token = parse_float_token(literal)
    if token is None:
        return None
    legacy_value = float(token.value)
    return Readback(
        literal=literal,
        legacy_value=legacy_value,
        legacy_is_negative_zero=_is_negative_zero(legacy_value),
        review_value=token.value,
        review_exponent=certified_exponent,
        token_exponent=token.exponent,
        review_is_negative_zero=token.value.is_zero() and token.is_negative,
    )


def issue(
    doc: Mapping[str, Any],
    specs: Mapping[PathTuple, CellSpec],
    *,
    relations: tuple[Relation, ...] | Mapping[tuple[PathTuple, PathTuple], int] = (),
    record_path: str | Path | None = None,
    indent: int = 4,
) -> IssuanceReport:
    """Issue the shortest legal TOML document satisfying every ``specs`` cell.

    ``relations`` states signed scale differences between cells,
    ``exponent[path_a] - exponent[path_b] == delta``, including delta zero
    for cells that must share one common scale. Raises
    :class:`CalibrationError` with a full receipt when no single document
    can cover every semantic requirement.
    """
    plan = _build_plan(doc, specs, _normalize_relations(relations))
    if plan.conflicts:
        raise CalibrationError(tuple(plan.conflicts))

    text = _render(doc, plan.selected, indent)
    legacy_doc = tomllib.loads(text)
    cells = tuple(
        _build_result(path, spec, plan.selected[path], legacy_doc)
        for path, spec in plan.ordered_specs
    )
    changed_paths = _append_record(record_path, cells)
    return IssuanceReport(
        text=text,
        cells=cells,
        changed_paths=frozenset(changed_paths),
        record_path=Path(record_path) if record_path is not None else None,
    )


def issue_file(
    doc: Mapping[str, Any],
    specs: Mapping[PathTuple, CellSpec],
    output: str | Path | IO[bytes],
    *,
    relations: tuple[Relation, ...] | Mapping[tuple[PathTuple, PathTuple], int] = (),
    record_path: str | Path | None = None,
    indent: int = 4,
) -> IssuanceReport:
    """Like :func:`issue`, but also write the document to ``output``."""
    report = issue(
        doc,
        specs,
        relations=relations,
        record_path=record_path,
        indent=indent,
    )
    if isinstance(output, (str, Path)):
        Path(output).write_text(report.text)
    else:
        output.write(report.text.encode())
    return report


@dataclass
class _Plan:
    ordered_specs: list[tuple[PathTuple, CellSpec]]
    selected: dict[PathTuple, str]
    conflicts: list[Conflict]


def _build_plan(
    doc: Mapping[str, Any],
    specs: Mapping[PathTuple, CellSpec],
    relations: tuple[Relation, ...],
) -> _Plan:
    plan = _Plan(ordered_specs=[], selected={}, conflicts=[])
    located = _locate_values(doc, frozenset(specs))
    for path, spec in specs.items():
        plan.ordered_specs.append((path, spec))
        if path not in located:
            plan.conflicts.append(
                Conflict(path, "specification path absent from document", (), ())
            )
            continue
        selected = _select_literal(path, spec, plan.conflicts)
        if selected is not None:
            plan.selected[path] = selected
    _check_relations(specs, relations, plan.conflicts)
    return plan


def _locate_values(doc: Any, wanted: frozenset[PathTuple]) -> dict[PathTuple, Any]:
    found: dict[PathTuple, Any] = {}

    def walk(node: Any, prefix: PathTuple) -> None:
        if prefix in wanted:
            found[prefix] = node
        if isinstance(node, Mapping):
            for key, value in node.items():
                walk(value, (*prefix, key))
        elif isinstance(node, (list, tuple)):
            for index, value in enumerate(node):
                walk(value, (*prefix, index))

    walk(doc, ())
    return found


def _select_literal(
    path: PathTuple,
    spec: CellSpec,
    conflicts: list[Conflict],
) -> str | None:
    from decimal import Decimal

    if not isinstance(spec.value, Decimal) or not spec.value.is_finite():
        conflicts.append(
            Conflict(path, "specification value must be a finite Decimal", (), ())
        )
        return None
    literals = spec.approved or _fallback_approvals(spec)
    observed = tuple(observe(lit, spec.exponent) for lit in literals)
    matches: list[str] = []
    for lit, readback in zip(literals, observed):
        token = parse_float_token(lit)
        if token is None or token.value != spec.value:
            continue
        if spec.value.is_zero() and token.is_negative != spec.value.is_signed():
            continue
        matches.append(lit)
    if not matches:
        conflicts.append(
            Conflict(
                path,
                "no approved literal holds the exact value and zero sign at scale",
                tuple(literals),
                observed,
            )
        )
        return None
    return min(matches, key=len)


def _fallback_approvals(spec: CellSpec) -> tuple[str, ...]:
    value = spec.value
    if value.is_zero():
        sign = "-" if value.is_signed() else ""
        return (f"{sign}0e{spec.exponent}",)
    coefficient = value.scaleb(-spec.exponent)
    integral = coefficient.to_integral_value()
    if coefficient != integral or integral == 0:
        return ()
    digits = str(abs(int(integral)))
    sign = "-" if value.is_signed() else ""
    return (f"{sign}{digits}e{spec.exponent}",)


def _check_relations(
    specs: Mapping[PathTuple, CellSpec],
    relations: tuple[Relation, ...],
    conflicts: list[Conflict],
) -> None:
    for path_a, path_b, delta in relations:
        spec_a = specs.get(path_a)
        spec_b = specs.get(path_b)
        if spec_a is None or spec_b is None:
            conflicts.append(
                Conflict(
                    path_a,
                    f"relation refers to unspecified cell {list(path_b)!r}",
                    (),
                    (),
                )
            )
            continue
        actual = spec_a.exponent - spec_b.exponent
        if actual != delta:
            conflicts.append(
                Conflict(
                    path_a,
                    f"scale relation to {list(path_b)!r} requires delta {delta}, "
                    f"observed {actual}",
                    (),
                    (
                        observe(_first_token(spec_a), spec_a.exponent),
                        observe(_first_token(spec_b), spec_b.exponent),
                    ),
                )
            )


def _first_token(spec: CellSpec) -> str:
    literals = spec.approved or _fallback_approvals(spec)
    return literals[0] if literals else ""


def _normalize_relations(
    relations: tuple[Relation, ...] | Mapping[tuple[PathTuple, PathTuple], int],
) -> tuple[Relation, ...]:
    if isinstance(relations, Mapping):
        return tuple(
            (path_a, path_b, delta)
            for (path_a, path_b), delta in relations.items()
        )
    return tuple(relations)


def _render(
    doc: Mapping[str, Any],
    selected: dict[PathTuple, str],
    indent: int,
) -> str:
    existing_strings = _collect_strings(doc)
    marker_by_literal: dict[str, str] = {}

    def marker_for(literal: str) -> str:
        marker = marker_by_literal.get(literal)
        if marker is None:
            marker = f"tomli_w_cal_{next(_marker_counter)}"
            while marker in existing_strings:
                marker = f"tomli_w_cal_{next(_marker_counter)}"
            marker_by_literal[literal] = marker
        return marker

    substituted = _substitute(doc, selected, marker_for, ())
    text = dumps(substituted, indent=indent)
    for literal, marker in marker_by_literal.items():
        text = text.replace(json.dumps(marker), literal)
    return text


def _collect_strings(node: Any) -> frozenset[str]:
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, Mapping):
            for key, child in value.items():
                if isinstance(key, str):
                    found.append(key)
                walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)

    walk(node)
    return frozenset(found)


def _substitute(
    node: Any,
    selected: dict[PathTuple, str],
    marker_for: Callable[[str], str],
    prefix: PathTuple,
) -> Any:
    if prefix in selected:
        return marker_for(selected[prefix])
    if isinstance(node, Mapping):
        return {
            key: _substitute(value, selected, marker_for, (*prefix, key))
            for key, value in node.items()
        }
    if isinstance(node, (list, tuple)):
        rendered = [
            _substitute(value, selected, marker_for, (*prefix, index))
            for index, value in enumerate(node)
        ]
        return type(node)(rendered)
    return node


def _build_result(
    path: PathTuple,
    spec: CellSpec,
    literal: str,
    legacy_doc: Any,
) -> CellResult:
    legacy_value = _navigate(legacy_doc, path)
    if not isinstance(legacy_value, float):
        raise CalibrationError(
            (
                Conflict(
                    path,
                    "legacy runtime did not read the emitted token as a float",
                    (literal,),
                    (),
                ),
            )
        )
    token = parse_float_token(literal)
    assert token is not None
    readback = Readback(
        literal=literal,
        legacy_value=legacy_value,
        legacy_is_negative_zero=_is_negative_zero(legacy_value),
        review_value=spec.value,
        review_exponent=spec.exponent,
        token_exponent=token.exponent,
        review_is_negative_zero=spec.value.is_zero() and spec.value.is_signed(),
    )
    _verify_readback(path, spec, readback)
    return CellResult(path=path, spec=spec, readback=readback)


def _verify_readback(path: PathTuple, spec: CellSpec, readback: Readback) -> None:
    expected_legacy = float(spec.value)
    if expected_legacy == 0.0:
        sign_ok = (
            readback.legacy_is_negative_zero == _is_negative_zero(expected_legacy)
        )
        magnitude_ok = readback.legacy_value == 0.0
    else:
        sign_ok = math.copysign(1.0, readback.legacy_value) == math.copysign(
            1.0, expected_legacy
        )
        magnitude_ok = readback.legacy_value == expected_legacy
    if not magnitude_ok or not sign_ok:
        raise CalibrationError(
            (
                Conflict(
                    path,
                    "legacy readback diverges from the calibrated value",
                    (readback.literal,),
                    (readback,),
                ),
            )
        )
    if readback.review_value != spec.value:
        raise CalibrationError(
            (
                Conflict(
                    path,
                    "review readback lost the exact calibrated value",
                    (readback.literal,),
                    (readback,),
                ),
            )
        )


def _navigate(doc: Any, path: PathTuple) -> Any:
    node = doc
    for part in path:
        node = node[part]
    return node


def _is_negative_zero(value: float) -> bool:
    return value == 0.0 and math.copysign(1.0, value) < 0.0


def _append_record(
    record_path: str | Path | None, cells: tuple[CellResult, ...]
) -> tuple[PathTuple, ...]:
    """Append only the cells whose signed literal actually changed.

    Earlier signed lines are never rewritten or re-emitted: the ledger is
    append-only, so an unchanged cell leaves the independent signed record
    untouched.
    """
    if record_path is None:
        return ()
    path = Path(record_path)
    previous = _read_record(path)
    changed: list[PathTuple] = []
    with path.open("a", encoding="utf-8") as ledger:
        for cell in cells:
            earlier = previous.get(cell.path)
            if earlier is not None and earlier["literal"] == cell.readback.literal:
                continue
            changed.append(cell.path)
            ledger.write(
                json.dumps(
                    {
                        "version": _RECORD_VERSION,
                        "path": list(cell.path),
                        **_record_entry(cell),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
    return tuple(changed)


def read_record(record_path: str | Path) -> dict[PathTuple, dict[str, Any]]:
    """Return the latest signed entry per cell in an append-only ledger."""
    return _read_record(Path(record_path))


def _read_record(path: Path) -> dict[PathTuple, dict[str, Any]]:
    if not path.exists():
        return {}
    latest: dict[PathTuple, dict[str, Any]] = {}
    for line_number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("version") != _RECORD_VERSION:
            raise CalibrationError(
                (
                    Conflict(
                        (),
                        f"unsupported record version in {path}:{line_number}",
                        (),
                        (),
                    ),
                )
            )
        latest[tuple(entry["path"])] = entry
    return latest


def _record_entry(cell: CellResult) -> dict[str, Any]:
    readback = cell.readback
    return {
        "literal": readback.literal,
        "legacy_value": _float_token(readback.legacy_value),
        "legacy_is_negative_zero": readback.legacy_is_negative_zero,
        "review_value": str(readback.review_value),
        "review_exponent": readback.review_exponent,
        "token_exponent": readback.token_exponent,
        "review_is_negative_zero": readback.review_is_negative_zero,
    }


def _float_token(value: float) -> str:
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "-inf" if value < 0 else "inf"
    return repr(value)


def _describe_conflict(conflict: Conflict) -> str:
    lines = [f"{list(conflict.path)}: {conflict.reason}"]
    if conflict.approved:
        lines.append(f"  approved literals: {list(conflict.approved)}")
    for readback in conflict.observed:
        if readback is None:
            lines.append("  observed: not a TOML float number token")
        else:
            lines.append(
                "  observed: "
                f"literal={readback.literal!r} "
                f"legacy={_float_token(readback.legacy_value)} "
                f"legacy_negative_zero={readback.legacy_is_negative_zero} "
                f"review={readback.review_value} "
                f"exponent={readback.review_exponent} "
                f"token_exponent={readback.token_exponent} "
                f"review_negative_zero={readback.review_is_negative_zero}"
            )
    return "\n".join(lines)
