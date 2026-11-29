"""Payload audits for integer CAN signals.

A payload audit collects everything that is known about a single frame
of a multiplexed message -- caller marked payload bits and numbered
:class:`reports <Report>` -- and determines which complete raw payloads
are still compatible with the evidence.

Reports either constrain one signal reading to a closed physical
interval or the magnitude of the difference between two readings.
Readings may be mapped to different signals on different multiplexer
paths, and a path is only eligible for a report if every signal the
report requires is actually present on that path.

All arithmetic uses the bit order, signedness, scale and offset of the
message definition. Selector signals are matched by their raw code,
interval endpoints are compared as decimal numbers and only integer
signals can be constrained.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from ..errors import AuditError
from ..utils import start_bit

if TYPE_CHECKING:
    from collections.abc import Hashable

    from ...typechecking import Codec
    from .message import Message
    from .signal import Signal

#: Domains larger than this many raw codes cannot be enumerated.
_DOMAIN_LIMIT = 2_000_000


@dataclass(frozen=True)
class AuditPath:
    """One multiplexer path of a message.

    :param selectors:
        The ordered ``(multiplexer_signal_name, raw_code)`` pairs that
        select the path. Empty for messages without multiplexers.
    :param signals:
        The signals that are active on the path, ordered by start bit.
    """

    selectors: tuple[tuple[str, int], ...]
    signals: tuple[Signal, ...]


@dataclass(frozen=True)
class SignalReading:
    """A report reading constraining one signal to a closed interval.

    :param signal:
        The signal object or its name. May be ``None`` when
        ``signal_map`` fully determines the signal on every eligible
        path.
    :param minimum:
        Inclusive lower bound of the physical value.
    :param maximum:
        Inclusive upper bound of the physical value.
    :param signal_map:
        Optional mapping of multiplexer raw codes to signal names, used
        when the same reading is carried by different signals on
        different multiplexer paths.
    """

    signal: str | Signal | None
    minimum: float
    maximum: float
    signal_map: dict[int, str] | None = None


@dataclass(frozen=True)
class DifferenceReading:
    """A report reading constraining the magnitude of the difference
    between two signal values to a closed interval.

    The sign of the difference is unknown, so the reading constrains
    ``abs(first - second)``. Each side may carry its own multiplexer
    signal map; a side may be ``None`` when its map fully determines
    the signal on every eligible path.
    """

    first: str | Signal | None
    second: str | Signal | None
    minimum: float
    maximum: float
    first_map: dict[int, str] | None = None
    second_map: dict[int, str] | None = None


@dataclass(frozen=True)
class BitReading:
    """A report reading fixing one payload bit (global bit numbering)."""

    bit: int
    value: int


class Report:
    """One numbered piece of evidence, bundling one or more readings."""

    def __init__(
        self,
        report_id: Hashable,
        *readings: SignalReading | DifferenceReading | BitReading,
    ) -> None:
        self.report_id = report_id
        self.readings: tuple[
            SignalReading | DifferenceReading | BitReading, ...
        ] = tuple(readings)

    def __repr__(self) -> str:
        return f"Report({self.report_id!r}, {self.readings!r})"


def _signal_name(signal: str | Signal | None) -> str | None:
    if signal is None:
        return None
    return signal.name if hasattr(signal, "name") else str(signal)


def _bit_positions(signal: Signal) -> tuple[int, ...]:
    """Return the global payload bit index occupied by each raw bit.

    The tuple index is the raw signal bit (0 = least significant bit)
    and the tuple value is the global payload bit index, where bit 0 is
    the most significant bit of the first byte (network numbering).
    """

    length = signal.length
    if signal.byte_order == "big_endian":
        msb = start_bit(signal)
        return tuple(msb + length - 1 - index for index in range(length))

    return tuple(
        8 * ((signal.start + index) // 8)
        + 7 - ((signal.start + index) % 8)
        for index in range(length)
    )


def _signed_value(signal: Signal, raw: int) -> int:
    if signal.is_signed and raw >= 1 << (signal.length - 1):
        return raw - (1 << signal.length)
    return raw


def _scaled(signal: Signal, raw: int) -> Decimal:
    value = _signed_value(signal, raw)
    return (
        Decimal(value) * Decimal(str(signal.scale))
        + Decimal(str(signal.offset))
    )


def _build_paths(message: Message) -> list[AuditPath]:
    codec = message._codecs
    if codec is None:
        raise AuditError(f'Message "{message.name}" has no initialized codec.')

    def walk(
        node: Codec,
        selectors: tuple[tuple[str, int], ...],
    ) -> list[tuple[tuple[tuple[str, int], ...], list[Signal]]]:
        node_signals = list(node["signals"])
        multiplexers = node["multiplexers"]

        if not multiplexers:
            return [(selectors, node_signals)]

        branches_per_mux: list[
            list[tuple[tuple[tuple[str, int], ...], list[Signal]]]
        ] = []
        for mux_name, mux_nodes in multiplexers.items():
            branches: list[
                tuple[tuple[tuple[str, int], ...], list[Signal]]
            ] = []
            for mux_id, sub_node in mux_nodes.items():
                for sub_selectors, sub_signals in walk(
                    sub_node, (*selectors, (mux_name, mux_id))
                ):
                    branches.append(
                        (sub_selectors, node_signals + sub_signals)
                    )
            branches_per_mux.append(branches)

        combined = branches_per_mux[0]
        for extra in branches_per_mux[1:]:
            merged: list[
                tuple[tuple[tuple[str, int], ...], list[Signal]]
            ] = []
            for selectors_a, signals_a in combined:
                for selectors_b, signals_b in extra:
                    known_selectors = {name for name, _ in selectors_a}
                    merged_selectors = selectors_a + tuple(
                        pair
                        for pair in selectors_b
                        if pair[0] not in known_selectors
                    )
                    known_signals = {signal.name for signal in signals_a}
                    merged_signals = signals_a + [
                        signal
                        for signal in signals_b
                        if signal.name not in known_signals
                    ]
                    merged.append((merged_selectors, merged_signals))
            combined = merged
        return combined

    paths: list[AuditPath] = []
    for selectors, signals in walk(codec, ()):
        unique = {signal.name: signal for signal in signals}
        ordered = tuple(sorted(unique.values(), key=start_bit))
        seen_bits: set[int] = set()
        for signal in ordered:
            for payload_bit in _bit_positions(signal):
                if not 0 <= payload_bit < 8 * message.length:
                    raise AuditError(
                        f'Signal "{signal.name}" extends beyond the '
                        f"{message.length} byte(s) of message "
                        f'"{message.name}".'
                    )
                if payload_bit in seen_bits:
                    raise AuditError(
                        f'Signal "{signal.name}" overlaps another active '
                        f"signal on path {selectors}; payload audits require "
                        "disjoint signal bits within a multiplexer path."
                    )
                seen_bits.add(payload_bit)
        paths.append(AuditPath(selectors, ordered))
    return paths


class _CompiledPath:
    """Constraint model of one multiplexer path under one evidence set."""

    def __init__(
        self,
        audit: PayloadAudit,
        path: AuditPath,
        reports: list[Report],
    ) -> None:
        self.audit = audit
        self.path = path
        self.signals = list(path.signals)
        self.name_to_signal = {signal.name: signal for signal in self.signals}
        self.positions = [_bit_positions(signal) for signal in self.signals]
        self.eligible = True
        self.known_mask = 0
        self.known_value = 0

        self.selector_fixes: dict[int, int] = {}
        for mux_name, mux_id in path.selectors:
            self.selector_fixes[self._index_of(mux_name)] = mux_id

        self.single_intervals: dict[int, list[tuple[Decimal, Decimal]]] = {}
        self.differences: list[tuple[int, int, Decimal, Decimal]] = []

        self._apply_known(audit.known_mask, audit.known_value)
        for report in reports:
            self._apply_report(report)

        self.domains: list[tuple[int, ...] | None] = []
        self._solve_cache: dict[tuple[tuple[int, int], ...], dict[int, int] | None] = {}
        if self.eligible:
            self._build_domains()

    def _index_of(self, name: str) -> int:
        for index, signal in enumerate(self.signals):
            if signal.name == name:
                return index
        raise AuditError(f'Signal "{name}" is not active on the requested path.')

    def _apply_known(self, mask: int, value: int) -> None:
        self.known_mask |= mask
        self.known_value = (self.known_value | value) & self.known_mask

    def _resolve(
        self,
        target: str | Signal | None,
        signal_map: dict[int, str] | None,
    ) -> Signal | None:
        name: str | None = None
        if signal_map is not None:
            for _, mux_id in reversed(self.path.selectors):
                name = signal_map.get(mux_id)
                if name is not None:
                    break
        if name is None:
            name = _signal_name(target)
        if name is None:
            return None
        return self.name_to_signal.get(name)

    def _apply_report(self, report: Report) -> None:
        for reading in report.readings:
            if isinstance(reading, BitReading):
                bit = 1 << (self.audit.bit_count - 1 - reading.bit)
                self.known_mask |= bit
                if reading.value:
                    self.known_value |= bit
                else:
                    self.known_value &= ~bit
                continue

            if isinstance(reading, SignalReading):
                signal = self._resolve(reading.signal, reading.signal_map)
                if signal is None:
                    self.eligible = False
                    return
                index = self._index_of(signal.name)
                self.single_intervals.setdefault(index, []).append(
                    (
                        Decimal(str(reading.minimum)),
                        Decimal(str(reading.maximum)),
                    )
                )
                continue

            first = self._resolve(reading.first, reading.first_map)
            second = self._resolve(reading.second, reading.second_map)
            if first is None or second is None:
                self.eligible = False
                return
            self.differences.append(
                (
                    self._index_of(first.name),
                    self._index_of(second.name),
                    Decimal(str(reading.minimum)),
                    Decimal(str(reading.maximum)),
                )
            )

    def _raw_passes_known(self, index: int, raw: int) -> bool:
        for bit_index, payload_bit in enumerate(self.positions[index]):
            mask = 1 << (self.audit.bit_count - 1 - payload_bit)
            if self.known_mask & mask:
                expected = 1 if self.known_value & mask else 0
                if ((raw >> bit_index) & 1) != expected:
                    return False
        return True

    def _build_domains(self) -> None:
        involved: set[int] = set(self.selector_fixes)
        involved.update(self.single_intervals)
        for first, second, _, _ in self.differences:
            involved.add(first)
            involved.add(second)
        for index, positions in enumerate(self.positions):
            for payload_bit in positions:
                mask = 1 << (self.audit.bit_count - 1 - payload_bit)
                if self.known_mask & mask:
                    involved.add(index)
                    break

        for index, signal in enumerate(self.signals):
            if index not in involved:
                self.domains.append(None)
                continue

            if signal.is_float:
                raise AuditError(
                    f'Signal "{signal.name}" is a float signal and cannot be '
                    "constrained by a payload audit."
                )

            if index in self.selector_fixes:
                fixed_raw = self.selector_fixes[index]
                if not self._raw_passes_known(index, fixed_raw):
                    self.eligible = False
                    self.domains.append(())
                    continue
                self.domains.append((fixed_raw,))
                continue

            domain = self._initial_domain(index, signal)
            if not domain:
                self.eligible = False
            self.domains.append(domain)

        if self.eligible:
            self._propagate()

    def _initial_domain(
        self, index: int, signal: Signal
    ) -> tuple[int, ...]:
        intervals = self.single_intervals.get(index, [])
        values: list[int] = []
        for raw in range(1 << signal.length):
            if not self._raw_passes_known(index, raw):
                continue
            if intervals:
                scaled = _scaled(signal, raw)
                if not all(low <= scaled <= high for low, high in intervals):
                    continue
            values.append(raw)

        if len(values) > _DOMAIN_LIMIT:
            raise AuditError(
                f'Signal "{signal.name}" still has {len(values)} possible raw '
                "codes after applying the reports; narrow the evidence so "
                f"that the domain stays below {_DOMAIN_LIMIT} values."
            )
        return tuple(values)

    def _propagate(self) -> None:
        queue = list(range(len(self.differences)))
        while queue:
            constraint_index = queue.pop()
            first, second, low, high = self.differences[constraint_index]
            first_domain = self.domains[first]
            second_domain = self.domains[second]
            if not first_domain or not second_domain:
                self.eligible = False
                return

            revised_first = self._revise(first, second, low, high)
            if not revised_first:
                self.eligible = False
                return
            if len(revised_first) != len(first_domain):
                self.domains[first] = revised_first
                queue.extend(
                    other
                    for other, constraint in enumerate(self.differences)
                    if first in constraint[:2]
                )

            revised_second = self._revise(second, first, low, high)
            if not revised_second:
                self.eligible = False
                return
            if len(revised_second) != len(second_domain):
                self.domains[second] = revised_second
                queue.extend(
                    other
                    for other, constraint in enumerate(self.differences)
                    if second in constraint[:2]
                )

    def _revise(
        self,
        index: int,
        partner_index: int,
        low: Decimal,
        high: Decimal,
    ) -> tuple[int, ...]:
        signal = self.signals[index]
        partner = self.signals[partner_index]
        partner_domain = self.domains[partner_index]
        assert partner_domain is not None
        partner_scaled = [_scaled(partner, raw) for raw in partner_domain]
        domain = self.domains[index]
        assert domain is not None
        kept: list[int] = []
        for raw in domain:
            scaled = _scaled(signal, raw)
            if any(
                low <= abs(scaled - other) <= high
                for other in partner_scaled
            ):
                kept.append(raw)
        return tuple(kept)

    def _satisfies(
        self,
        first: int,
        first_raw: int,
        second: int,
        second_raw: int,
        low: Decimal,
        high: Decimal,
    ) -> bool:
        difference = abs(
            _scaled(self.signals[first], first_raw)
            - _scaled(self.signals[second], second_raw)
        )
        return low <= difference <= high

    def solve(
        self, fixed: dict[int, int] | None = None
    ) -> dict[int, int] | None:
        if not self.eligible:
            return None

        fixed = fixed or {}
        cache_key = tuple(sorted(fixed.items()))
        if cache_key in self._solve_cache:
            cached = self._solve_cache[cache_key]
            return None if cached is None else dict(cached)

        for index, raw in fixed.items():
            domain = self.domains[index]
            if domain is None or raw not in domain:
                self._solve_cache[cache_key] = None
                return None

        assignment: dict[int, int] = dict(fixed)
        indices = [
            index
            for index, domain in enumerate(self.domains)
            if domain is not None and index not in assignment
        ]

        def consistent() -> bool:
            for first, second, low, high in self.differences:
                if first in assignment and second in assignment:
                    if not self._satisfies(
                        first,
                        assignment[first],
                        second,
                        assignment[second],
                        low,
                        high,
                    ):
                        return False
            return True

        def backtrack() -> dict[int, int] | None:
            if len(assignment) == len(indices) + len(fixed):
                return dict(assignment)

            candidate = min(
                (index for index in indices if index not in assignment),
                key=lambda index: len(self.domains[index]),  # type: ignore[arg-type]
            )
            domain = self.domains[candidate]
            assert domain is not None
            for raw in domain:
                assignment[candidate] = raw
                if consistent():
                    result = backtrack()
                    if result is not None:
                        return result
            assignment.pop(candidate, None)
            return None

        result = backtrack()
        self._solve_cache[cache_key] = None if result is None else dict(result)
        return result

    def pack(self, assignment: dict[int, int]) -> bytes:
        value = self.known_value
        for index, raw in assignment.items():
            for bit_index, payload_bit in enumerate(self.positions[index]):
                if (raw >> bit_index) & 1:
                    value |= 1 << (self.audit.bit_count - 1 - payload_bit)
        return value.to_bytes(self.audit.byte_count, "big")


class PayloadAudit:
    """Audit the possible payloads of one multiplexed CAN message.

    :param message:
        The DBC message to audit. Only integer signals can be
        constrained by reports or known bits.
    :param known_bits:
        Mapping of global payload bit index (0 = most significant bit
        of the first byte) to the known bit value ``0`` or ``1``.
    :param reports:
        Numbered :class:`Report` objects describing the received
        measurement evidence.
    """

    def __init__(
        self,
        message: Message,
        known_bits: dict[int, int] | None = None,
        reports: list[Report] | None = None,
    ) -> None:
        self.message = message
        self.byte_count = message.length
        self.bit_count = 8 * message.length

        float_signals = [
            signal.name for signal in message.signals if signal.is_float
        ]
        if float_signals:
            raise AuditError(
                "Payload audits only support integer signals, but message "
                f'"{message.name}" contains float signal(s): '
                f"{', '.join(float_signals)}."
            )

        self.known_mask = 0
        self.known_value = 0
        for bit, bit_value in (known_bits or {}).items():
            if not 0 <= bit < self.bit_count:
                raise AuditError(
                    f"Known payload bit {bit} is outside the message "
                    f"({self.bit_count} bits)."
                )
            if bit_value not in (0, 1):
                raise AuditError(f"Known payload bit {bit} must be 0 or 1.")
            mask = 1 << (self.bit_count - 1 - bit)
            self.known_mask |= mask
            if bit_value:
                self.known_value |= mask

        self.paths = _build_paths(message)
        self.reports: list[Report] = []
        self._compiled: dict[AuditPath, _CompiledPath] = {}
        for report in reports or []:
            self._validate_report(report)
            self.reports.append(report)
        self._recompute()

    def _all_signal_names(self) -> set[str]:
        return {
            signal.name
            for path in self.paths
            for signal in path.signals
        }

    def _validate_report(self, report: Report) -> None:
        if any(existing.report_id == report.report_id
               for existing in self.reports):
            raise AuditError(
                f"Duplicate report id {report.report_id!r}."
            )
        if not report.readings:
            raise AuditError(
                f"Report {report.report_id!r} contains no readings."
            )

        all_names = self._all_signal_names()
        for reading in report.readings:
            if isinstance(reading, BitReading):
                if not 0 <= reading.bit < self.bit_count:
                    raise AuditError(
                        f"Report {report.report_id!r} references payload bit "
                        f"{reading.bit}, but the message only has "
                        f"{self.bit_count} bits."
                    )
                if reading.value not in (0, 1):
                    raise AuditError(
                        f"Report {report.report_id!r} uses invalid bit value "
                        f"{reading.value}."
                    )
                continue

            if isinstance(reading, SignalReading):
                self._check_name(report.report_id, reading.signal, all_names)
                self._check_map(
                    report.report_id, reading.signal_map, all_names
                )
                if reading.signal is None and not reading.signal_map:
                    raise AuditError(
                        f"Report {report.report_id!r} names neither a signal "
                        "nor a signal map."
                    )
            else:
                self._check_name(report.report_id, reading.first, all_names)
                self._check_name(report.report_id, reading.second, all_names)
                self._check_map(
                    report.report_id, reading.first_map, all_names
                )
                self._check_map(
                    report.report_id, reading.second_map, all_names
                )
                if reading.first is None and not reading.first_map:
                    raise AuditError(
                        f"Report {report.report_id!r} first side names neither "
                        "a signal nor a signal map."
                    )
                if reading.second is None and not reading.second_map:
                    raise AuditError(
                        f"Report {report.report_id!r} second side names neither "
                        "a signal nor a signal map."
                    )
                if reading.minimum < 0:
                    raise AuditError(
                        f"Report {report.report_id!r} difference intervals "
                        "must use non-negative bounds."
                    )

            if reading.minimum > reading.maximum:
                raise AuditError(
                    f"Report {report.report_id!r} has an empty interval "
                    f"[{reading.minimum}, {reading.maximum}]."
                )

    def _check_name(
        self,
        report_id: Hashable,
        target: str | Signal | None,
        all_names: set[str],
    ) -> None:
        name = _signal_name(target)
        if name is not None and name not in all_names:
            raise AuditError(
                f"Report {report_id!r} references unknown signal {name!r}."
            )

    def _check_map(
        self,
        report_id: Hashable,
        signal_map: dict[int, str] | None,
        all_names: set[str],
    ) -> None:
        if signal_map is None:
            return
        for mapped in signal_map.values():
            if mapped not in all_names:
                raise AuditError(
                    f"Report {report_id!r} signal map references unknown "
                    f"signal {mapped!r}."
                )

    def _recompute(self) -> None:
        self._compiled = {
            path: _CompiledPath(self, path, self.reports)
            for path in self.paths
        }

    def add_report(self, report: Report) -> None:
        """Add one numbered report and re-evaluate every path."""

        self._validate_report(report)
        self.reports.append(report)
        self._recompute()

    def remove_report(self, report_id: Hashable) -> None:
        """Remove the report with the given id and re-evaluate every path."""

        remaining = [
            report
            for report in self.reports
            if report.report_id != report_id
        ]
        if len(remaining) == len(self.reports):
            raise AuditError(f"No report with id {report_id!r}.")
        self.reports = remaining
        self._recompute()

    def _resolve_path(
        self, path: AuditPath | tuple[tuple[str, int], ...]
    ) -> AuditPath:
        if isinstance(path, AuditPath):
            if path not in self._compiled:
                raise AuditError("Unknown audit path.")
            return path
        for candidate in self.paths:
            if candidate.selectors == path:
                return candidate
        raise AuditError(f"No audit path with selectors {path!r}.")

    def is_feasible(self) -> bool:
        """``True`` if at least one complete payload fits the evidence."""

        return any(
            compiled.eligible and compiled.solve() is not None
            for compiled in self._compiled.values()
        )

    def feasible_paths(self) -> list[AuditPath]:
        """All multiplexer paths that still admit a complete payload."""

        return [
            path
            for path, compiled in self._compiled.items()
            if compiled.eligible and compiled.solve() is not None
        ]

    def feasible_selectors(self) -> list[tuple[tuple[str, int], ...]]:
        """Raw selector combinations of every feasible path."""

        return [path.selectors for path in self.feasible_paths()]

    def _feasible_with(self, reports: list[Report]) -> bool:
        for path in self.paths:
            compiled = _CompiledPath(self, path, reports)
            if compiled.eligible and compiled.solve() is not None:
                return True
        return False

    def unsat_core(self) -> tuple[Hashable, ...] | None:
        """Return an inclusion-minimal set of report ids ruling out every
        payload, or ``None`` if the current evidence is feasible.
        """

        if self.is_feasible():
            return None

        core = [report.report_id for report in self.reports]
        for report_id in list(core):
            trial = [
                report
                for report in self.reports
                if report.report_id in core
                and report.report_id != report_id
            ]
            if not self._feasible_with(trial):
                core.remove(report_id)
        return tuple(core)

    def column(
        self,
        path: AuditPath | tuple[tuple[str, int], ...],
        signal: str | Signal,
    ) -> tuple[int, ...]:
        """Raw codes that a signal can take on a path in a fully
        satisfying frame.

        A raw code is only returned when a complete frame exists that
        satisfies every report while the signal carries that code.
        """

        resolved_path = self._resolve_path(path)
        compiled = self._compiled[resolved_path]
        name = _signal_name(signal)
        assert name is not None
        index = compiled._index_of(name)
        domain = compiled.domains[index]
        if domain is None:
            size = 1 << compiled.signals[index].length
            if size > _DOMAIN_LIMIT:
                raise AuditError(
                    f'Signal "{name}" has {size} possible raw codes; narrow '
                    "the evidence before requesting its column."
                )
            domain = tuple(range(size))

        achievable: list[int] = []
        for raw in domain:
            if compiled.solve({index: raw}) is not None:
                achievable.append(raw)
        return tuple(achievable)

    def witness(
        self,
        path: AuditPath | tuple[tuple[str, int], ...],
    ) -> bytes:
        """Return one complete payload that satisfies the evidence on
        the given path.
        """

        resolved_path = self._resolve_path(path)
        compiled = self._compiled[resolved_path]
        assignment = compiled.solve()
        if assignment is None:
            raise AuditError(
                f"Path {resolved_path.selectors!r} has no satisfying payload."
            )
        return compiled.pack(assignment)

    def verify(self, payload: bytes) -> bool:
        """Check whether a complete candidate payload satisfies every
        active constraint on its multiplexer path.
        """

        if len(payload) != self.byte_count:
            return False

        value = int.from_bytes(payload, "big")
        if value & self.known_mask != self.known_value:
            return False

        for compiled in self._compiled.values():
            if not compiled.eligible:
                continue
            if not self._verify_selectors(value, compiled):
                continue
            if value & compiled.known_mask != compiled.known_value:
                continue
            if self._verify_constraints(value, compiled):
                return True
        return False

    def _verify_selectors(
        self, value: int, compiled: _CompiledPath
    ) -> bool:
        for index, expected in compiled.selector_fixes.items():
            if self._extract_raw(value, compiled, index) != expected:
                return False
        return True

    def _extract_raw(
        self, value: int, compiled: _CompiledPath, index: int
    ) -> int:
        raw = 0
        for bit_index, payload_bit in enumerate(compiled.positions[index]):
            if (value >> (self.bit_count - 1 - payload_bit)) & 1:
                raw |= 1 << bit_index
        return raw

    def _verify_constraints(
        self, value: int, compiled: _CompiledPath
    ) -> bool:
        raws = [
            self._extract_raw(value, compiled, index)
            for index in range(len(compiled.signals))
        ]
        for index, intervals in compiled.single_intervals.items():
            scaled = _scaled(compiled.signals[index], raws[index])
            if not all(low <= scaled <= high for low, high in intervals):
                return False
        for first, second, low, high in compiled.differences:
            difference = abs(
                _scaled(compiled.signals[first], raws[first])
                - _scaled(compiled.signals[second], raws[second])
            )
            if not low <= difference <= high:
                return False
        return True
