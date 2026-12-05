"""Build GTKWave archives for signed-off bench traces.

An *archive* pairs a GTKWave save file with the single text translation filter
that a legacy duty panel can attach to every trace.  Each trace is a combined
vector selecting either scalar VCD variables or individual bits of vector VCD
variables, most-significant source bit first.

The builder is deliberately conservative:

* the VCD original is opened once and never written;
* every sample is looked up by its original VCD identity and *actual* bit
  coordinate, so a display alias cannot invent source bits;
* a translation filter may contain at most one label for one actual formatted
  token;
* approved bit orders have a cost.  The cheapest feasible assignment of orders
  wins, with approval-table order breaking cost ties;
* no external filter process is configured; only a text filter file is used.

Only the deterministic formats are handled here: binary, hexadecimal, octal,
and unsigned/signed decimal, over definite 0/1 source bits.
"""

from __future__ import annotations

import bisect
import io
import itertools
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from vcd.gtkw import GTKWSave, make_translation_filter
from vcd.reader import TokenKind, tokenize

DataFormat = Literal["bin", "hex", "oct", "dec", "signed"]

_SUPPORTED_FORMATS: tuple[str, ...] = ("bin", "hex", "oct", "dec", "signed")


class ArchiveError(ValueError):
    """A sign-off archive cannot be built from the supplied inputs."""


@dataclass(frozen=True)
class SourceBit:
    """One actual source bit of the VCD original.

    :param variable: original VCD reference, e.g. ``"bench.alpha"`` for a plain
        vector or ``"bench.alpha[1:0]"`` for a range-declared vector.
    :param index: actual VCD bit coordinate, where bit 0 is the vector's
        least-significant bit for a plain vector, and a range-declared
        vector's coordinates are the indices written in its declaration.
    """

    variable: str
    index: int


@dataclass(frozen=True)
class ApprovedOrder:
    """One approved most-significant-first order of a lane's source bits."""

    bits: tuple[SourceBit, ...]
    cost: int = 0
    sequence: int = 0
    """Position of this row in the approval table; breaks cost ties."""


@dataclass(frozen=True)
class Lane:
    """One combined trace to emit, with its approved source-bit orders."""

    name: str
    datafmt: DataFormat
    orders: tuple[ApprovedOrder, ...]


@dataclass(frozen=True)
class Sample:
    """One already-verified sample of a lane.

    ``values`` gives the value of every source bit at ``time``.  The builder
    re-reads those bits from the VCD original and refuses to continue if the
    declared values differ.

    If the shared table already uses this sample's formatted token for another
    label, and ``allow_unshared`` is set, the sample is emitted as an
    unfiltered actual-value trace instead of writing a conflicting entry.
    """

    lane: str
    time: int
    values: Mapping[SourceBit, int]
    label: str
    allow_unshared: bool = False


@dataclass(frozen=True)
class ChosenOrder:
    """An approved order selected for a lane."""

    lane: str
    bits: tuple[SourceBit, ...]
    cost: int
    sequence: int
    display: tuple[str, ...] = ()
    """Readable ``(index)reference`` spellings for each chosen bit."""


@dataclass(frozen=True)
class SampleResult:
    """How a verified sample was rendered into the archive."""

    lane: str
    time: int
    label: str
    token: str
    shared: bool
    values: tuple[tuple[SourceBit, int], ...]
    reason: str = ""


@dataclass
class ArchiveResult:
    """Generated archive text plus its provenance."""

    chosen: dict[str, ChosenOrder]
    samples: list[SampleResult]
    filter_text: str
    save_text: str
    total_cost: int
    provenance: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class _VarInfo:
    lookup_name: str
    emit_name: str
    canonical_name: str
    size: int
    offset: int
    id_code: str


class _VcdDatabase:
    """A single in-memory parse of one VCD original."""

    def __init__(
        self,
        vars_by_name: dict[str, _VarInfo],
        vars_by_id: dict[str, _VarInfo],
        changes: list[tuple[int, str, object]],
    ) -> None:
        self.vars_by_name = vars_by_name
        self.vars_by_id = vars_by_id
        self.changes = changes
        by_id: dict[str, list[tuple[int, object]]] = {}
        for time, id_code, value in changes:
            by_id.setdefault(id_code, []).append((time, value))
        self._times = {key: [time for time, _ in rows] for key, rows in by_id.items()}
        self._rows = by_id

    def resolve(self, bit: SourceBit) -> tuple[_VarInfo, int]:
        info = self.vars_by_name.get(bit.variable)
        if info is not None:
            relative = bit.index - info.offset
        else:
            info = self.vars_by_id.get(bit.variable)
            if info is None:
                raise ArchiveError(
                    f"Unknown VCD identity {bit.variable!r}; "
                    "use the original VCD reference, not a display alias"
                )
            relative = bit.index
        if not 0 <= relative < info.size:
            raise ArchiveError(
                f"Bit {bit.index} is outside {info.emit_name!r} "
                f"({info.size} bits starting at coordinate {info.offset})"
            )
        return info, relative

    def canonical(self, bit: SourceBit) -> SourceBit:
        """Map any spelling of a bit to its actual VCD identity and coordinate.

        The canonical variable is the identifier code shared by true VCD
        aliases, so two names for the same bits collapse to one source bit.
        """
        info, relative = self.resolve(bit)
        return SourceBit(info.canonical_name, info.offset + relative)

    def emit_name(self, bit: SourceBit) -> str:
        """Return the VCD identity a canonical bit is traced by."""
        info, _relative = self.resolve(bit)
        return info.emit_name

    def bit(self, bit: SourceBit, time: int) -> int | None:
        info, relative = self.resolve(bit)
        rows = self._rows.get(info.id_code)
        if not rows:
            return None
        times = self._times[info.id_code]
        position = bisect.bisect_right(times, time)
        if position == 0:
            return None
        value = rows[position - 1][1]
        if not isinstance(value, int):
            return None
        return (value >> relative) & 1


def _scope_name(stack: Sequence[str]) -> str:
    return ".".join(part for part in stack if part)


def _qualify(scope: str, reference: str) -> str:
    return f"{scope}.{reference}" if scope else reference


def _read_vcd(path: Path) -> _VcdDatabase:
    vars_by_name: dict[str, _VarInfo] = {}
    vars_by_id: dict[str, _VarInfo] = {}
    changes: list[tuple[int, str, object]] = []
    scopes: list[str] = []
    current_time = 0

    with path.open("rb") as stream:
        for token in tokenize(stream):
            kind = token.kind
            if kind is TokenKind.SCOPE:
                scopes.append(token.scope.ident)
            elif kind is TokenKind.UPSCOPE:
                if scopes:
                    scopes.pop()
            elif kind is TokenKind.VAR:
                decl = token.var
                scope = _scope_name(scopes)
                lookup_name = _qualify(scope, decl.reference)
                if decl.bit_index is None:
                    emit_name = lookup_name
                    offset = 0
                elif isinstance(decl.bit_index, int):
                    emit_name = _qualify(scope, f"{decl.reference}[{decl.bit_index}]")
                    offset = 0
                else:
                    msb, lsb = decl.bit_index
                    emit_name = _qualify(scope, f"{decl.reference}[{msb}:{lsb}]")
                    offset = lsb
                existing = vars_by_id.get(decl.id_code)
                if existing is not None:
                    # A VCD alias: the same id code declared under another name.
                    # It refers to the original bits and adds no new source bits.
                    info = _VarInfo(
                        lookup_name=lookup_name,
                        emit_name=emit_name,
                        canonical_name=existing.canonical_name,
                        size=decl.size,
                        offset=existing.offset,
                        id_code=decl.id_code,
                    )
                else:
                    info = _VarInfo(
                        lookup_name=lookup_name,
                        emit_name=emit_name,
                        canonical_name=lookup_name,
                        size=decl.size,
                        offset=offset,
                        id_code=decl.id_code,
                    )
                vars_by_id[decl.id_code] = info
                vars_by_name[lookup_name] = info
                vars_by_name[emit_name] = info
                vars_by_name[decl.id_code] = info
            elif kind is TokenKind.CHANGE_TIME:
                current_time = token.time_change
            elif kind is TokenKind.CHANGE_SCALAR:
                change = token.scalar_change
                value = int(change.value) if change.value in "01" else change.value
                changes.append((current_time, change.id_code, value))
            elif kind is TokenKind.CHANGE_VECTOR:
                change = token.vector_change
                changes.append((current_time, change.id_code, change.value))
            elif kind is TokenKind.CHANGE_REAL:
                change = token.real_change
                changes.append((current_time, change.id_code, change.value))
            elif kind is TokenKind.CHANGE_STRING:
                change = token.string_change
                changes.append((current_time, change.id_code, change.value))

    return _VcdDatabase(vars_by_name, vars_by_id, changes)


def _signed(value: int, size: int) -> int:
    if value >= 1 << (size - 1):
        return value - (1 << size)
    return value


def _format_token(value: int, datafmt: DataFormat, size: int) -> str:
    if datafmt == "bin":
        return format(value, f"0{size}b")
    if datafmt == "hex":
        return format(value, f"0{int(math.ceil(size / 4))}x")
    if datafmt == "oct":
        return format(value, f"0{int(math.ceil(size / 3))}o")
    if datafmt == "dec":
        return format(value, "d")
    if datafmt == "signed":
        return format(_signed(value, size), "d")
    raise ArchiveError(f"Unsupported data format {datafmt!r}")


def _combined_value(bits: Sequence[SourceBit], values: Mapping[SourceBit, int]) -> int:
    value = 0
    for bit in bits:
        try:
            bit_value = values[bit]
        except KeyError:
            raise ArchiveError(f"Sample does not give a value for {bit}") from None
        if bit_value not in (0, 1):
            raise ArchiveError(
                f"Sample value for {bit} is {bit_value!r}; only definite 0/1 "
                "samples are handled"
            )
        value = (value << 1) | bit_value
    return value


def _canonical_order(
    order: ApprovedOrder, database: _VcdDatabase
) -> ApprovedOrder:
    return ApprovedOrder(
        tuple(database.canonical(bit) for bit in order.bits), order.cost, order.sequence
    )


def _canonical_values(
    sample: Sample, lane: Lane, database: _VcdDatabase
) -> dict[SourceBit, int]:
    """Key a sample's declared values by canonical source bits.

    Any spelling of the same original bit collapses to one actual identity, so
    an alias cannot multiply source bits.
    """
    canonical: dict[SourceBit, int] = {}
    for bit, value in sample.values.items():
        key = database.canonical(bit)
        if key in canonical and canonical[key] != value:
            raise ArchiveError(
                f"Sample {sample.lane!r}@{sample.time} gives conflicting values "
                f"for the same original bit {key}"
            )
        canonical[key] = value
    return canonical


def _prepare(
    lanes: Sequence[Lane],
    samples: Sequence[Sample],
    database: _VcdDatabase,
) -> tuple[list[Lane], list[Sample]]:
    """Canonicalize and validate lanes and samples against the VCD original."""
    names = [lane.name for lane in lanes]
    if len(set(names)) != len(names):
        raise ArchiveError("Lane names must be unique")

    prepared_lanes = [
        Lane(
            lane.name,
            lane.datafmt,
            tuple(_canonical_order(order, database) for order in lane.orders),
        )
        for lane in lanes
    ]
    lane_by_name = {lane.name: lane for lane in prepared_lanes}

    prepared_samples: list[Sample] = []
    for sample in samples:
        lane = lane_by_name.get(sample.lane)
        if lane is None:
            raise ArchiveError(f"Sample refers to unknown lane {sample.lane!r}")
        values = _canonical_values(sample, lane, database)
        expected = frozenset(lane.orders[0].bits)
        provided = frozenset(values)
        if provided != expected:
            raise ArchiveError(
                f"Sample {sample.lane!r}@{sample.time} does not cover the lane's "
                f"source bits (missing={sorted(map(str, expected - provided))}, "
                f"extra={sorted(map(str, provided - expected))})"
            )
        for bit, declared in values.items():
            actual = database.bit(bit, sample.time)
            if actual is None:
                raise ArchiveError(
                    f"Sample {sample.lane!r}@{sample.time}: {bit} is not a definite "
                    "0/1 value in the VCD original"
                )
            if actual != declared:
                raise ArchiveError(
                    f"Sample {sample.lane!r}@{sample.time}: declared {bit}={declared} "
                    f"but VCD original has {bit}={actual}; refusing to archive "
                    "tampered values"
                )
        prepared_samples.append(
            Sample(
                lane=sample.lane,
                time=sample.time,
                values=values,
                label=sample.label,
                allow_unshared=sample.allow_unshared,
            )
        )

    _validate(prepared_lanes)
    return prepared_lanes, prepared_samples


def _validate(lanes: Sequence[Lane]) -> None:
    for lane in lanes:
        if lane.datafmt not in _SUPPORTED_FORMATS:
            raise ArchiveError(f"Unsupported data format {lane.datafmt!r}")
        if not lane.orders:
            raise ArchiveError(f"Lane {lane.name!r} has no approved orders")
        bit_sets = {frozenset(order.bits) for order in lane.orders}
        if len(bit_sets) != 1:
            raise ArchiveError(
                f"Lane {lane.name!r} has approved orders over different source bits"
            )
        if not next(iter(bit_sets)):
            raise ArchiveError(f"Lane {lane.name!r} has an empty order")
        for order in lane.orders:
            if order.cost < 0:
                raise ArchiveError(f"Negative cost on lane {lane.name!r}")


def _assignment_key(
    assignment: Sequence[ApprovedOrder],
) -> tuple[int, tuple[int, ...], tuple[int, ...]]:
    sequences = tuple(order.sequence for order in assignment)
    return (
        sum(order.cost for order in assignment),
        tuple(sorted(sequences)),
        sequences,
    )


def _sample_tokens(
    lanes: Sequence[Lane],
    samples: Sequence[Sample],
    assignment: Sequence[ApprovedOrder],
) -> list[tuple[Sample, Lane, ApprovedOrder, int, str]]:
    by_name = {lane.name: (lane, order) for lane, order in zip(lanes, assignment)}
    resolved: list[tuple[Sample, Lane, ApprovedOrder, int, str]] = []
    for sample in samples:
        lane, order = by_name[sample.lane]
        value = _combined_value(order.bits, sample.values)
        token = _format_token(value, lane.datafmt, len(order.bits))
        resolved.append((sample, lane, order, value, token))
    return resolved


def _assignment_is_shareable(
    lanes: Sequence[Lane],
    samples: Sequence[Sample],
    assignment: Sequence[ApprovedOrder],
) -> bool:
    mandatory: dict[str, set[str]] = {}
    for sample, _lane, _order, _value, token in _sample_tokens(
        lanes, samples, assignment
    ):
        if not sample.allow_unshared:
            mandatory.setdefault(token, set()).add(sample.label)
    return all(len(labels) <= 1 for labels in mandatory.values())


def _choose_orders(
    lanes: Sequence[Lane], samples: Sequence[Sample]
) -> tuple[ApprovedOrder, ...]:
    feasible = [
        assignment
        for assignment in itertools.product(*(lane.orders for lane in lanes))
        if _assignment_is_shareable(lanes, samples, assignment)
    ]
    if not feasible:
        raise ArchiveError(
            "No approved order assignment can place the required labels in one "
            "shared translation filter"
        )
    return min(feasible, key=_assignment_key)


def _bit_paths(bits: Sequence[SourceBit]) -> list[dict[str, object]]:
    return [{"variable": bit.variable, "index": bit.index} for bit in bits]


def build_archive(
    vcd_path: str | Path,
    lanes: Sequence[Lane],
    samples: Sequence[Sample],
    filter_path: str,
    dumpfile_name: str | None = None,
) -> ArchiveResult:
    """Build save-file and translation-filter text for an archive.

    The VCD original is parsed once.  All candidate orders and all samples are
    evaluated from that single in-memory timeline.

    ``dumpfile_name`` is written into the save file as a relative path (default:
    the VCD file name), so the archive stays re-openable when the save file, the
    filter file, and the VCD live in the same directory.
    """
    path = Path(vcd_path)
    database = _read_vcd(path)
    lanes, samples = _prepare(lanes, samples, database)

    assignment = _choose_orders(lanes, samples)
    by_name = {lane.name: (lane, order) for lane, order in zip(lanes, assignment)}
    resolved = _sample_tokens(lanes, samples, assignment)

    labels_by_token: dict[str, set[str]] = {}
    mandatory_labels: dict[str, set[str]] = {}
    for sample, _lane, _order, _value, token in resolved:
        labels_by_token.setdefault(token, set()).add(sample.label)
        if not sample.allow_unshared:
            mandatory_labels.setdefault(token, set()).add(sample.label)

    table_labels: dict[str, str] = {}
    for token, labels in labels_by_token.items():
        mandatory = sorted(mandatory_labels.get(token, set()))
        if len(mandatory) > 1:
            raise ArchiveError(
                f"Translation token {token!r} is mandatory for several labels "
                f"{mandatory}; a shared table cannot describe one token twice"
            )
        table_labels[token] = mandatory[0] if mandatory else sorted(labels)[0]

    sample_results: list[SampleResult] = []
    display_entries: dict[str, tuple[str, str, int, int | None]] = {}
    for sample, lane, order, value, token in resolved:
        table_label = table_labels[token]
        labels = labels_by_token[token]
        if sample.label == table_label:
            shared = True
            existing = display_entries.get(token)
            if existing is not None and existing[0] != sample.label:
                raise ArchiveError(
                    f"Displayed token {token!r} would carry conflicting labels"
                )
            display_entries.setdefault(
                token, (sample.label, lane.datafmt, len(order.bits), value)
            )
            reason = "shared table entry"
        else:
            if not sample.allow_unshared:
                raise ArchiveError(
                    f"Displayed token {token!r} is used by {sorted(labels)} and "
                    f"{sample.label!r} cannot be rendered without a conflicting entry"
                )
            shared = False
            reason = (
                f"token {token!r} is the shared label {table_label!r}; "
                f"{sample.label!r} is emitted as an actual-value trace"
            )
        sample_results.append(
            SampleResult(
                lane=sample.lane,
                time=sample.time,
                label=sample.label,
                token=token,
                shared=shared,
                values=tuple(
                    sorted(
                        sample.values.items(),
                        key=lambda item: (item[0].variable, item[0].index),
                    )
                ),
                reason=reason,
            )
        )

    groups: dict[tuple[str, int | None], list[tuple[int, str]]] = {}
    for token, (label, datafmt, size, value) in display_entries.items():
        key = (datafmt, size if datafmt in ("bin", "hex", "oct") else None)
        groups.setdefault(key, []).append((value, label))
    filter_lines: list[str] = []
    for (datafmt, size), entries in sorted(
        groups.items(),
        key=lambda item: (_SUPPORTED_FORMATS.index(item[0][0]), item[0][1] or 0),
    ):
        filter_lines.extend(
            make_translation_filter(
                translations=sorted(entries),
                datafmt=datafmt,
                size=size,
            ).splitlines()
        )
    filter_text = "\n".join(filter_lines) + ("\n" if filter_lines else "")
    displayed_tokens = {line.split(" ", 1)[0] for line in filter_lines}
    for token in display_entries:
        if token not in displayed_tokens:
            raise ArchiveError(
                f"Displayed token {token!r} cannot be represented in the shared table"
            )

    save_buffer = io.StringIO()
    gtkw = GTKWSave(save_buffer)
    gtkw.dumpfile(dumpfile_name or path.name, abspath=False)
    gtkw.comment(
        "Archive generated from the unmodified VCD original.",
        "Every bit below is a named VCD source bit; aliases add no source bits.",
    )
    for lane in lanes:
        order = by_name[lane.name][1]
        gtkw.comment(
            f"{lane.name}: datafmt={lane.datafmt} width={len(order.bits)} "
            f"cost={order.cost} approval={order.sequence}"
        )
        gtkw.trace_combined(
            lane.name,
            [_trace_member(bit, database) for bit in order.bits],
            datafmt=lane.datafmt,
            translate_filter_file=filter_path,
        )
    for result in sample_results:
        if result.shared:
            continue
        lane, order = by_name[result.lane]
        gtkw.comment(
            f"actual sample {result.lane}@{result.time}: token {result.token} "
            f"label {result.label} is not in the shared table"
        )
        gtkw.trace_combined(
            f"{result.lane}_actual_{result.time}",
            [_trace_member(bit, database) for bit in order.bits],
            datafmt=lane.datafmt,
        )
    save_text = save_buffer.getvalue()

    total_cost = sum(order.cost for order in assignment)
    provenance: dict[str, object] = {
        "vcd": str(path),
        "filter": filter_path,
        "total_cost": total_cost,
        "orders": [
            {
                "lane": lane.name,
                "cost": order.cost,
                "approval_sequence": order.sequence,
                "bits_msb_first": _bit_paths(order.bits),
            }
            for lane, order in zip(lanes, assignment)
        ],
        "samples": [
            {
                "lane": result.lane,
                "time": result.time,
                "label": result.label,
                "token": result.token,
                "shared": result.shared,
                "reason": result.reason,
                "source_bits": [
                    {"variable": bit.variable, "index": bit.index, "value": value}
                    for bit, value in result.values
                ],
            }
            for result in sample_results
        ],
        "filter_keys": sorted(display_entries),
    }

    return ArchiveResult(
        chosen={
            lane.name: ChosenOrder(
                lane.name,
                order.bits,
                order.cost,
                order.sequence,
                tuple(
                    f"({bit.index}){_short_name(database.emit_name(bit))}"
                    for bit in order.bits
                ),
            )
            for lane, order in zip(lanes, assignment)
        },
        samples=sample_results,
        filter_text=filter_text,
        save_text=save_text,
        total_cost=total_cost,
        provenance=provenance,
    )


def write_archive(
    result: ArchiveResult,
    save_path: str | Path,
    filter_path: str | Path,
    provenance_path: str | Path | None = None,
) -> None:
    """Write the generated save file, filter file, and optional provenance JSON."""
    Path(filter_path).write_text(result.filter_text, encoding="ascii")
    Path(save_path).write_text(result.save_text, encoding="ascii")
    if provenance_path is not None:
        provenance = dict(result.provenance)
        vcd = Path(str(provenance.get("vcd", "")))
        if vcd.is_absolute():
            base = Path(save_path).resolve().parent
            provenance["vcd"] = str(vcd.resolve().relative_to(base))
        Path(provenance_path).write_text(
            json.dumps(provenance, indent=2) + "\n", encoding="utf-8"
        )


def _trace_member(bit: SourceBit, database: _VcdDatabase) -> str | tuple[int, str]:
    """Return a trace_combined member, omitting the index for scalar wires."""
    name = database.emit_name(bit)
    info, _relative = database.resolve(bit)
    if info.size == 1 and info.offset == 0 and bit.index == 0:
        return name
    return (bit.index, name)


def _short_name(emit_name: str) -> str:
    """Render a trace reference without its vector range suffix."""
    base, sep, suffix = emit_name.rpartition("[")
    if sep and suffix.endswith("]"):
        return base
    return emit_name


def summarise(result: ArchiveResult) -> str:
    """Return a human-readable sign-off summary."""
    lines = [f"total cost: {result.total_cost}"]
    for lane, chosen in result.chosen.items():
        lines.append(
            f"{lane}: {' '.join(chosen.display)}  cost={chosen.cost} "
            f"approval={chosen.sequence}"
        )
    for sample in result.samples:
        state = "shared" if sample.shared else "actual-only"
        lines.append(
            f"{sample.lane}@{sample.time}: {sample.token} -> {sample.label} "
            f"({state})"
        )
    return "\n".join(lines)
