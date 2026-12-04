"""Reconstruct feasible CD pin processes from a complete record window.

The solver treats every bridge pin-read slot as a level variable and enumerates
the binary CD assignments. An assignment is a feasible "real pin process"
when replaying the native bridge emission rules from
:mod:`carrier_audit.protocol` reproduces every logged status byte and every
recorded silent slot, together with any independent level readings.

Byte verdicts are the projection of the feasible processes onto the beat that
carries each original byte: a byte is *determined in carrier* only when every
feasible process puts its beat at CD high, *determined without carrier* when
every process puts it low, otherwise it must wait for supplementary evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from .model import (
    LABEL_IN_CARRIER,
    LABEL_NO_CARRIER,
    LABEL_PENDING,
    Window,
    PinRead,
)
from .protocol import ReadPrediction, predict_read


@dataclass(frozen=True)
class ReadTrace:
    read: PinRead
    level: int
    prediction: ReadPrediction


@dataclass(frozen=True)
class ChainSimulation:
    traces: tuple[ReadTrace, ...]
    emitted: tuple[tuple[int, Optional[int], str], ...]  # (read_index, payload, trigger)

    @property
    def payloads(self) -> list[int]:
        return [payload for _, payload, _ in self.emitted if payload is not None]


def simulate_chain(window: Window, levels: Sequence[int]) -> ChainSimulation:
    """Replay the bridge state machine for one level per read slot."""
    if len(levels) != len(window.reads):
        raise ValueError(
            f"level count {len(levels)} does not match read count {len(window.reads)}"
        )
    baseline = window.origin_cd
    traces: list[ReadTrace] = []
    emitted: list[tuple[int, Optional[int], str]] = []
    for index, (read, level) in enumerate(zip(window.reads, levels)):
        prediction = predict_read(level, baseline, read.mask, read.forced)
        traces.append(ReadTrace(read=read, level=level, prediction=prediction))
        if prediction.emitted:
            trigger = read.trigger or ("forced" if read.forced else "notify")
            emitted.append((index, prediction.payload, trigger))
        baseline = prediction.new_baseline
    return ChainSimulation(traces=tuple(traces), emitted=tuple(emitted))


def _record_matches(window: Window, simulation: ChainSimulation) -> list[str]:
    """Compare a simulated chain against the archived status log."""
    problems: list[str] = []
    for index, trace in enumerate(simulation.traces):
        read = trace.read
        predicted = trace.prediction
        if read.recorded_byte is not None:
            if not predicted.emitted:
                problems.append(
                    f"read#{index} t={read.t}: record has status byte 0x{read.recorded_byte:02x} "
                    f"but bridge would stay silent at mask 0x{read.mask:02x}"
                )
            elif predicted.payload != read.recorded_byte:
                problems.append(
                    f"read#{index} t={read.t}: recorded 0x{read.recorded_byte:02x} but "
                    f"simulated 0x{predicted.payload:02x} (level={trace.level}, mask=0x{read.mask:02x}, "
                    f"forced={read.forced})"
                )
            elif read.trigger in ("notify", "forced"):
                expected_forced = read.trigger == "forced"
                if read.forced != expected_forced:
                    problems.append(
                        f"read#{index} t={read.t}: trigger {read.trigger!r} disagrees with "
                        f"forced flag {read.forced}"
                    )
        elif predicted.emitted:
            problems.append(
                f"read#{index} t={read.t}: slot is recorded as silent but simulation emits "
                f"0x{predicted.payload:02x} (level={trace.level}, mask=0x{read.mask:02x})"
            )
    logged = [read.recorded_byte for read in window.reads if read.recorded_byte is not None]
    simulated = simulation.payloads
    if logged != simulated:
        problems.append(
            f"status sequence mismatch: logged={[f'0x{b:02x}' for b in logged]} "
            f"simulated={[f'0x{b:02x}' for b in simulated]}"
        )
    return problems


@dataclass(frozen=True)
class ByteVerdict:
    byte_id: str
    label: str
    feasible_levels: frozenset[int]
    read_order: Optional[int]
    basis: str


@dataclass
class AuditResult:
    window: Window
    feasible_levels_by_read: list[frozenset[int]]
    assignments: tuple[dict[int, int], ...]
    byte_verdicts: dict[str, ByteVerdict]
    witness: Optional[dict[int, int]]
    conflicts: tuple[str, ...]
    fixed_by_read: dict[int, int]

    @property
    def consistent(self) -> bool:
        return bool(self.assignments)

    def verdict(self, byte_id: str) -> ByteVerdict:
        return self.byte_verdicts[byte_id]

    def label_counts(self) -> dict[str, list[str]]:
        counts: dict[str, list[str]] = {
            LABEL_IN_CARRIER: [],
            LABEL_NO_CARRIER: [],
            LABEL_PENDING: [],
        }
        for byte_id, verdict in self.byte_verdicts.items():
            counts[verdict.label].append(byte_id)
        return counts


def _fixed_levels(window: Window, extra: Optional[dict[int, int]] = None) -> dict[int, int]:
    fixed: dict[int, int] = {}
    for index, read in enumerate(window.reads):
        observation = window.fixed_level_for_read(read)
        if observation is not None:
            fixed[index] = observation
    if extra:
        for index, level in extra.items():
            if index in fixed and fixed[index] != level:
                raise ValueError(
                    f"conflicting fixed level for read#{index}: "
                    f"observation={fixed[index]} extra={level}"
                )
            fixed[index] = level
    return fixed


def solve_read_levels(
    window: Window,
    extra_fixed: Optional[dict[int, int]] = None,
) -> tuple[tuple[dict[int, int], ...], dict[int, frozenset[int]], tuple[str, ...], dict[int, int]]:
    """Enumerate all read-level assignments compatible with the record."""
    read_count = len(window.reads)
    fixed = _fixed_levels(window, extra_fixed)
    conflicts: list[str] = []
    assignments: list[dict[int, int]] = []
    levels_by_read: list[set[int]] = [set() for _ in range(read_count)]

    for mask_bits in range(1 << read_count):
        levels = [(mask_bits >> index) & 1 for index in range(read_count)]
        if any(levels[index] != level for index, level in fixed.items()):
            continue
        simulation = simulate_chain(window, levels)
        problems = _record_matches(window, simulation)
        if problems:
            continue
        assignment = {index: levels[index] for index in range(read_count)}
        assignments.append(assignment)
        for index, level in enumerate(levels):
            levels_by_read[index].add(level)

    if not assignments:
        probe_levels = [fixed.get(index, 0) for index in range(read_count)]
        probe = simulate_chain(window, probe_levels)
        conflicts = tuple(_record_matches(window, probe)) or (
            "no CD level assignment satisfies the complete status log"
        )

    return (
        tuple(assignments),
        {index: frozenset(values) for index, values in enumerate(levels_by_read)},
        tuple(conflicts),
        fixed,
    )


def classify_window(
    window: Window,
    extra_fixed: Optional[dict[int, int]] = None,
) -> AuditResult:
    """Classify every original byte in ``window`` by carrier determinacy."""
    assignments, feasible_by_read, conflicts, fixed = solve_read_levels(window, extra_fixed)

    byte_to_read: dict[str, int] = {}
    for index, read in enumerate(window.reads):
        for byte_id in read.byte_ids:
            byte_to_read[byte_id] = index
    for record in window.bytes_:
        if record.byte_id not in byte_to_read and record.sample_id:
            matched = window.read_by_sample(record.sample_id)
            if matched is not None:
                byte_to_read[record.byte_id] = window.reads.index(matched)

    verdicts: dict[str, ByteVerdict] = {}
    all_byte_ids = [record.byte_id for record in window.bytes_]
    for read in window.reads:
        all_byte_ids.extend(read.byte_ids)
    for byte_id in dict.fromkeys(all_byte_ids):
        read_index = byte_to_read.get(byte_id)
        if read_index is None:
            verdicts[byte_id] = ByteVerdict(
                byte_id=byte_id,
                label=LABEL_PENDING,
                feasible_levels=frozenset({0, 1}),
                read_order=None,
                basis="byte has no bridge read/sample slot on the aligned axis",
            )
            continue
        levels = feasible_by_read.get(read_index, frozenset())
        if not assignments:
            label = LABEL_PENDING
            basis = "record inconsistent: no feasible pin process"
        elif levels == frozenset({1}):
            label = LABEL_IN_CARRIER
            basis = (
                f"every compatible pin process puts read#{read_index} "
                f"(t={window.reads[read_index].t}) CD high"
            )
        elif levels == frozenset({0}):
            label = LABEL_NO_CARRIER
            basis = (
                f"every compatible pin process puts read#{read_index} "
                f"(t={window.reads[read_index].t}) CD low"
            )
        else:
            label = LABEL_PENDING
            basis = (
                f"compatible processes allow CD levels {sorted(levels)} at "
                f"read#{read_index} (t={window.reads[read_index].t}); supplementary "
                "reading required"
            )
        verdicts[byte_id] = ByteVerdict(
            byte_id=byte_id,
            label=label,
            feasible_levels=frozenset(levels),
            read_order=read_index,
            basis=basis,
        )

    witness = assignments[0] if assignments else None
    return AuditResult(
        window=window,
        feasible_levels_by_read=[feasible_by_read[i] for i in range(len(window.reads))],
        assignments=assignments,
        byte_verdicts=verdicts,
        witness=witness,
        conflicts=conflicts,
        fixed_by_read=fixed,
    )


@dataclass(frozen=True)
class WitnessCheck:
    ok: bool
    problems: tuple[str, ...]
    payloads: tuple[int, ...]
    traces: tuple[ReadTrace, ...]


def check_witness(window: Window, levels_by_read: dict[int, int] | Sequence[int]) -> WitnessCheck:
    """Verify one concrete pin-process assignment against all notifications."""
    if isinstance(levels_by_read, dict):
        levels = [levels_by_read.get(index, window.origin_cd) for index in range(len(window.reads))]
    else:
        levels = list(levels_by_read)
    simulation = simulate_chain(window, levels)
    problems = _record_matches(window, simulation)
    return WitnessCheck(
        ok=not problems,
        problems=tuple(problems),
        payloads=tuple(simulation.payloads),
        traces=simulation.traces,
    )


def hold_last_sample(
    known_samples: Sequence[tuple[float, int]],
    t: float,
    default: Optional[int] = None,
) -> Optional[int]:
    """House adjudication rule: use the last actual sampled carrier at or before ``t``.

    ``known_samples`` is ordered ``(time, cd_level)`` from the collector's own
    sampling history. When no sample exists at or before ``t`` the default
    (the window origin state when available) is returned.
    """
    level = default
    for sample_t, sample_level in known_samples:
        if sample_t <= t + 1e-9:
            level = sample_level
        else:
            break
    return level
