"""Worked archive example for the bench sign-off scenario.

Run from the repository root::

    python examples/archive/build_archive.py

It writes ``archive.gtkw``, ``archive.xlate``, and ``archive.json`` next to
``bench.vcd``.  The VCD original is only read.
"""

from __future__ import annotations

from pathlib import Path

from vcd.archive import (
    ApprovedOrder,
    Lane,
    Sample,
    SourceBit,
    build_archive,
    summarise,
    write_archive,
)

HERE = Path(__file__).with_name("bench.vcd")
ALPHA_MSB = (SourceBit("bench.alpha", 1), SourceBit("bench.alpha", 0))
ALPHA_DEFAULT = ApprovedOrder(ALPHA_MSB, cost=0, sequence=1)
BETA_MSB = (SourceBit("bench.beta", 1), SourceBit("bench.beta", 0))
BETA_SWAPPED = ApprovedOrder(tuple(reversed(BETA_MSB)), cost=1, sequence=3)
BETA_DEFAULT = ApprovedOrder(BETA_MSB, cost=0, sequence=2)
GAMMA_MSB = (
    SourceBit("bench.gamma", 2),
    SourceBit("bench.gamma", 1),
    SourceBit("bench.gamma", 0),
)
GAMMA_DEFAULT = ApprovedOrder(GAMMA_MSB, cost=0, sequence=4)

LANES = (
    Lane("alpha", "bin", (ALPHA_DEFAULT,)),
    Lane("beta", "bin", (BETA_DEFAULT, BETA_SWAPPED)),
    Lane("gamma", "bin", (GAMMA_DEFAULT,)),
)

SAMPLES = (
    Sample(
        lane="alpha",
        time=0,
        values={SourceBit("bench.alpha", 1): 1, SourceBit("bench.alpha", 0): 0},
        label="BOOT",
    ),
    Sample(
        lane="beta",
        time=0,
        values={SourceBit("bench.beta", 1): 1, SourceBit("bench.beta", 0): 0},
        label="RUN",
    ),
    Sample(
        lane="beta",
        time=10,
        values={SourceBit("bench.beta", 1): 0, SourceBit("bench.beta", 0): 1},
        label="IDLE",
        allow_unshared=True,
    ),
    Sample(
        lane="gamma",
        time=10,
        values={
            SourceBit("bench.gamma", 2): 0,
            SourceBit("bench.gamma", 1): 1,
            SourceBit("bench.gamma", 0): 0,
        },
        label="MODE_A",
    ),
)


def main() -> None:
    result = build_archive(HERE, LANES, SAMPLES, "archive.xlate")
    write_archive(
        result,
        save_path=HERE.with_name("archive.gtkw"),
        filter_path=HERE.with_name("archive.xlate"),
        provenance_path=HERE.with_name("archive.json"),
    )
    print(summarise(result))
    print()
    print("filter:")
    print(result.filter_text, end="")
    print()
    print("save:")
    print(result.save_text, end="")


if __name__ == "__main__":
    main()
