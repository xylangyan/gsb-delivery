"""Resolve a later correction to an old byte-to-status stopwatch.

The correction may choose exactly one offset from the *listed adjacent
equidistant* candidate positions. The single offset shifts every gate
(关卡) of the same acquisition head together: gate ``g`` at byte-clock
position ``p_g`` is aligned to status-grid slot ``p_g + delta``.

Every candidate is judged against one and the same real pin process: the
CD waveform recovered from the whole status log of the window. A candidate
is feasible only when every gate's recorded collector sample equals the
process level at its aligned slot (and the augmented record still has a
satisfying pin process). Rejected candidates yield concrete
counterexamples naming the gate, the aligned slot and the conflicting
evidence byte.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

from .model import (
    LABEL_IN_CARRIER,
    LABEL_NO_CARRIER,
    LABEL_PENDING,
    CorrectionSpec,
    Gate,
)
from .process import classify_window, solve_read_levels


def listed_offsets(start: int, count: int, step: int = 1) -> tuple[int, ...]:
    """Return the listed adjacent equidistant offset positions."""
    if count <= 0:
        raise ValueError("count must be positive")
    return tuple(start + index * step for index in range(count))


@dataclass(frozen=True)
class GateLabel:
    gate: Gate
    delta: int
    aligned_slot: int
    level: Optional[int]
    label: str
    delivery_tag: str
    basis: str


@dataclass(frozen=True)
class Counterexample:
    delta: int
    gate_id: str
    byte_id: str
    byte_position: int
    aligned_slot: int
    gate_observed_cd: int
    process_cd: Optional[int]
    reason: str


@dataclass(frozen=True)
class OffsetVerdict:
    delta: int
    feasible: bool
    feasible_process_count: int
    labels: tuple[GateLabel, ...]
    counterexamples: tuple[Counterexample, ...]
    note: str = ""


@dataclass
class CorrectionResult:
    spec: CorrectionSpec
    status_slot_levels: dict[int, int]
    offsets: tuple[OffsetVerdict, ...]
    feasible_offsets: tuple[int, ...]
    selected_offset: Optional[int]
    status_assignment_count: int

    def verdict(self, delta: int) -> OffsetVerdict:
        for offset_verdict in self.offsets:
            if offset_verdict.delta == delta:
                return offset_verdict
        raise KeyError(f"offset {delta} is not among the listed candidates")

    def delivery_labels(self, delta: Optional[int] = None) -> tuple[GateLabel, ...]:
        chosen = self.selected_offset if delta is None else delta
        if chosen is None:
            raise ValueError("no unique feasible offset; pass delta explicitly")
        return self.verdict(chosen).labels


def _label_for_level(level: Optional[int]) -> str:
    if level == 1:
        return LABEL_IN_CARRIER
    if level == 0:
        return LABEL_NO_CARRIER
    return LABEL_PENDING


def _evidence_suffix(window, aligned_slot: int) -> str:
    read = next((r for r in window.reads if r.slot == aligned_slot), None)
    if read is None:
        return ""
    if read.recorded_byte is not None:
        return (
            f"; status evidence at s={aligned_slot}: 0x{read.recorded_byte:02x} "
            f"mask=0x{read.mask:02x} trigger={read.trigger or ('forced' if read.forced else 'notify')}"
        )
    return f"; bridge read at s={aligned_slot} is silent under mask=0x{read.mask:02x}"


def resolve_correction(spec: CorrectionSpec) -> CorrectionResult:
    """Evaluate every listed candidate offset against one pin process."""
    audit = classify_window(spec.window)
    slot_levels: dict[int, int] = {0: spec.window.origin_cd}
    if audit.witness is not None:
        for index, read in enumerate(spec.window.reads):
            if read.slot is not None and index in audit.witness:
                slot_levels[read.slot] = audit.witness[index]

    read_index_by_slot: dict[int, int] = {
        read.slot: index
        for index, read in enumerate(spec.window.reads)
        if read.slot is not None
    }

    verdicts: list[OffsetVerdict] = []
    for delta in spec.candidates:
        labels: list[GateLabel] = []
        counterexamples: list[Counterexample] = []
        extra_fixed: dict[int, int] = {}
        origin_gate_conflict = False

        for gate in spec.gates:
            aligned_slot = gate.byte_position + delta
            process_level = slot_levels.get(aligned_slot)
            label = _label_for_level(process_level)
            delivery_tag = (
                f"HEAD={spec.head_id}/{gate.gate_id}/offset={delta:+d}/{label}"
            )
            basis = (
                f"byte {gate.byte_id} at stopwatch position p={gate.byte_position} "
                f"aligns to status slot s={aligned_slot} (delta={delta:+d}); "
                f"single pin process CD={process_level}"
            )
            labels.append(
                GateLabel(
                    gate=gate,
                    delta=delta,
                    aligned_slot=aligned_slot,
                    level=process_level,
                    label=label,
                    delivery_tag=delivery_tag,
                    basis=basis,
                )
            )

            if aligned_slot == 0:
                if gate.observed_cd != spec.window.origin_cd:
                    origin_gate_conflict = True
                    counterexamples.append(
                        Counterexample(
                            delta=delta,
                            gate_id=gate.gate_id,
                            byte_id=gate.byte_id,
                            byte_position=gate.byte_position,
                            aligned_slot=aligned_slot,
                            gate_observed_cd=gate.observed_cd,
                            process_cd=spec.window.origin_cd,
                            reason=(
                                f"gate {gate.gate_id} sampled CD={gate.observed_cd} but aligned "
                                f"slot is the window origin whose bridge-last-state record is "
                                f"CD={spec.window.origin_cd}"
                                + _evidence_suffix(spec.window, 0)
                            ),
                        )
                    )
                continue

            if aligned_slot not in read_index_by_slot:
                counterexamples.append(
                    Counterexample(
                        delta=delta,
                        gate_id=gate.gate_id,
                        byte_id=gate.byte_id,
                        byte_position=gate.byte_position,
                        aligned_slot=aligned_slot,
                        gate_observed_cd=gate.observed_cd,
                        process_cd=process_level,
                        reason=(
                            f"aligned slot s={aligned_slot} has no bridge read on the status "
                            "time axis"
                        ),
                    )
                )
                continue

            read_index = read_index_by_slot[aligned_slot]
            extra_fixed[read_index] = gate.observed_cd
            if process_level is not None and gate.observed_cd != process_level:
                counterexamples.append(
                    Counterexample(
                        delta=delta,
                        gate_id=gate.gate_id,
                        byte_id=gate.byte_id,
                        byte_position=gate.byte_position,
                        aligned_slot=aligned_slot,
                        gate_observed_cd=gate.observed_cd,
                        process_cd=process_level,
                        reason=(
                            f"gate {gate.gate_id} ({gate.byte_id}) collector sample CD="
                            f"{gate.observed_cd} disagrees with the one status-compatible pin "
                            f"process CD={process_level} at aligned slot s={aligned_slot}"
                            + _evidence_suffix(spec.window, aligned_slot)
                        ),
                    )
                )

        assignments, _, csp_conflicts, _ = solve_read_levels(spec.window, extra_fixed)
        feasible_count = len(assignments)
        csp_infeasible = feasible_count == 0
        feasible = (
            not counterexamples
            and not origin_gate_conflict
            and feasible_count > 0
        )
        note = ""
        if csp_infeasible and not counterexamples:
            note = "; ".join(csp_conflicts[:3])
        elif not feasible and counterexamples:
            note = "offset contradicts the shared pin process at the listed gates"
        elif feasible and feasible_count > 1:
            note = "offset feasible but the augmented process is not unique"

        verdicts.append(
            OffsetVerdict(
                delta=delta,
                feasible=feasible,
                feasible_process_count=feasible_count,
                labels=tuple(labels),
                counterexamples=tuple(counterexamples),
                note=note,
            )
        )

    feasible_offsets = tuple(verdict.delta for verdict in verdicts if verdict.feasible)
    selected = feasible_offsets[0] if len(feasible_offsets) == 1 else None
    return CorrectionResult(
        spec=spec,
        status_slot_levels=slot_levels,
        offsets=tuple(verdicts),
        feasible_offsets=feasible_offsets,
        selected_offset=selected,
        status_assignment_count=len(audit.assignments),
    )
