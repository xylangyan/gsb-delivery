"""Deterministic SEG-Y fixtures reproducing the task's worked volumes.

These are *our* review fixtures (not the untouched original library volumes):

* ``small4.segy`` - four physical traces, same inline, crosslines
  ``10, 11, 12, 11`` in physical read order (the primary joint-signing
  example: 甲 takes 0,3 and 乙 takes 1,2).
* ``small5.segy`` - the same volume plus a fifth trace with crossline 12
  (乙's last station may take trace 2 or 4; the earliest-set rule picks 2;
  the restricted-range variant forces 乙 onto 3,4).
* ``long_repeat.segy`` - 300 traces with long contiguous runs of repeated
  header keys and a repeated crossline run, used with compressed ranges.

All fixtures use big-endian 16-bit integer samples with deterministic,
trace-distinct values so reconciliation can fingerprint exact sample bytes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional, Sequence

from segpy.binary_reel_header import BinaryReelHeader
from segpy.encoding import ASCII
from segpy.packer import make_header_packer
from segpy.toolkit import (write_binary_reel_header, write_binary_values,
                            write_textual_reel_header, write_trace_header)
from segpy.trace_header import TraceHeaderRev1


SMALL_INLINE = 2024
SMALL_SAMPLES_PER_TRACE = 8
SMALL4_CROSSLINES: tuple[int, ...] = (10, 11, 12, 11)
SMALL5_CROSSLINES: tuple[int, ...] = (10, 11, 12, 11, 12)

LONG_INLINE = 3001
LONG_SAMPLES_PER_TRACE = 16
LONG_CROSSLINES: tuple[int, ...] = (
    (100,) * 30 + (101,) * 100 + (102,) * 100 + (101,) * 70
)


def small_sample_value(trace_ordinal: int, sample_index: int) -> int:
    return (trace_ordinal + 1) * 10 + sample_index


def long_sample_value(trace_ordinal: int, sample_index: int) -> int:
    return trace_ordinal * LONG_SAMPLES_PER_TRACE + sample_index + 1


def write_segy_volume(path: str | Path,
                      crosslines: Sequence[int],
                      inline_number: int,
                      samples_per_trace: int = 8,
                      sample_value: Optional[Callable[[int, int], int]] = None,
                      endian: str = ">",
                      data_sample_format: int = 3) -> Path:
    """Write a minimal but fully Segpy-compatible SEG-Y volume.

    Every trace gets the same inline and the given per-physical-ordinal
    crossline; trace ``t`` carries deterministic samples from
    ``sample_value(t, j)``.  Trace headers are packed by the frozen Segpy
    ``TraceHeaderRev1`` packer and samples as the requested SEG-Y type
    (default code 3 = big-endian signed int16).
    """
    if sample_value is None:
        def sample_value(trace_ordinal: int, sample_index: int) -> int:
            return (trace_ordinal + 1) * 10 + sample_index

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    textual_lines = [
        "C 1 GSB1109 PERSONAL-60129 supplementary survey attribution fixture",
        "C 2 physical trace order is zero-based; duplicate inline/crossline keys kept",
    ] + [""] * 38

    binary_header = BinaryReelHeader(
        job_id_num=60129,
        line_num=1109,
        reel_num=1,
        sample_interval=1000,
        num_samples=samples_per_trace,
        original_field_num_samples=samples_per_trace,
        data_sample_format=data_sample_format,
        num_extended_textual_headers=0,
    )

    trace_packer = make_header_packer(TraceHeaderRev1, endian)

    with path.open("wb") as fh:
        write_textual_reel_header(fh, textual_lines, ASCII)
        write_binary_reel_header(fh, binary_header, endian)

        for ordinal, crossline in enumerate(crosslines):
            trace_header = TraceHeaderRev1(
                line_sequence_num=ordinal + 1,
                file_sequence_num=ordinal + 1,
                field_record_num=ordinal + 1,
                trace_num=ordinal + 1,
                ensemble_num=ordinal + 1,
                num_samples=samples_per_trace,
                sample_interval=1000,
                inline_number=inline_number,
                crossline_number=int(crossline),
                data_use=1,
            )
            write_trace_header(fh, trace_header, trace_packer)
            samples = [sample_value(ordinal, j) for j in range(samples_per_trace)]
            write_binary_values(fh, samples, "int16", endian=endian)

    return path


def build_small4(out_dir: str | Path) -> Path:
    return write_segy_volume(
        Path(out_dir) / "small4.segy",
        SMALL4_CROSSLINES, SMALL_INLINE,
        samples_per_trace=SMALL_SAMPLES_PER_TRACE,
        sample_value=small_sample_value)


def build_small5(out_dir: str | Path) -> Path:
    return write_segy_volume(
        Path(out_dir) / "small5.segy",
        SMALL5_CROSSLINES, SMALL_INLINE,
        samples_per_trace=SMALL_SAMPLES_PER_TRACE,
        sample_value=small_sample_value)


def build_long_repeat(out_dir: str | Path) -> Path:
    return write_segy_volume(
        Path(out_dir) / "long_repeat.segy",
        LONG_CROSSLINES, LONG_INLINE,
        samples_per_trace=LONG_SAMPLES_PER_TRACE,
        sample_value=long_sample_value)


def build_all_fixtures(out_dir: str | Path = "task/data") -> dict[str, Path]:
    out = Path(out_dir)
    return {
        "small4": build_small4(out),
        "small5": build_small5(out),
        "long_repeat": build_long_repeat(out),
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build worked SEG-Y fixtures")
    parser.add_argument("--out-dir", default="task/data")
    args = parser.parse_args()
    for name, path in build_all_fixtures(args.out_dir).items():
        print("{} -> {}".format(name, path))
