"""
Witness delivery for the RES handover reconstruction.

A witness is always a whole completed volume — never an isolated segment,
even if only one segment needed checking.  Every delivered witness is
opened with standard resfo and rechecked segment by segment against the
template and the assignment that produced it.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import Union

import numpy as np

import resfo
from resfo.types import MessType

from .model import VolumeTemplate
from .solver import SolveResult


class WitnessError(Exception):
    """A delivered volume does not recheck against its source template."""


def recheck_volume(
    volume: bytes, template: VolumeTemplate, assignment: dict = None
) -> bool:
    """
    Open the volume with standard resfo and recheck it segment by segment:
    record count, keyword, resfo type, element count and payload of every
    record must match the template completed with the given assignment.
    Message-type empty records and ordinary zero-length arrays are checked
    through their distinct resfo types.
    """
    assignment = assignment or {}
    entries = list(resfo.lazy_read(io.BytesIO(volume), resfo.Format.UNFORMATTED))
    if len(entries) != len(template.records):
        raise WitnessError(
            f"volume holds {len(entries)} records, expected "
            f"{len(template.records)}; isolated segments are not acceptable"
        )
    for index, (entry, spec) in enumerate(zip(entries, template.records)):
        if entry.read_keyword() != spec.keyword:
            raise WitnessError(
                f"record {index}: keyword {entry.read_keyword()!r} "
                f"!= {spec.keyword!r}"
            )
        if entry.read_type() != spec.type_str:
            raise WitnessError(f"record {index}: type mismatch for {spec.keyword!r}")
        if entry.read_length() != spec.length:
            raise WitnessError(f"record {index}: length mismatch for {spec.keyword!r}")
        segment = template.render_record(index, assignment)
        [(_, expected)] = resfo.read(io.BytesIO(segment), resfo.Format.UNFORMATTED)
        got = entry.read_array()
        if isinstance(expected, MessType):
            if not isinstance(got, MessType):
                raise WitnessError(
                    f"record {index}: expected a MESS record, got an array"
                )
        elif (
            isinstance(got, MessType)
            or got.dtype != expected.dtype
            or not np.array_equal(got, expected)
        ):
            raise WitnessError(f"record {index}: payload mismatch")
    return True


@dataclass(frozen=True)
class Witness:
    """One delivered witness volume, readable in full by standard resfo."""

    path: Path
    sheets: frozenset
    periods: tuple


def deliver_witnesses(
    template: VolumeTemplate,
    result: SolveResult,
    directory: Union[str, PathLike],
) -> list:
    """
    Deliver one witness per distinct legal volume.  Pending cells get one
    witness per surviving reading of the volume; each witness is the whole
    volume and is rechecked segment by segment before delivery.
    """
    directory = Path(directory)
    witnesses = []
    for completion in result.distinct_legal():
        label = "-".join(sorted(completion.sheets)) or "original"
        path = directory / f"witness_{label}.RES"
        path.write_bytes(completion.volume)
        recheck_volume(completion.volume, template, completion.assignment)
        witnesses.append(Witness(path, completion.sheets, completion.periods))
    return witnesses
