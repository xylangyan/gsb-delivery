"""Input model for a recovery package.

A package is a JSON document describing the delivered rolls.  Each physical
line is four raw bytes (hex encoded).  Lines may carry sparse signed
annotations (the "locally signed original fields" of the brief) and a roll may
be delivered as a :class:`Block` of identical template lines repeated many
times in compressed form.

The schema is deliberately explicit so the same engine can drive the
canonical fixtures shipped with this tool and a package assembled by an
external delivery harness::

    {
      "machine_layouts": {"12AB": ["A"], "XG34": ["B"], "SW": ["A","B"]},
      "cohorts": [{"id": "H-SW", "rolls": ["RS1","RS2"], "h_line": 3}],
      "rolls": [
        {"id": "R12A", "machine": "12AB", "shift": "H",
         "lines": [{"hex": "58482020", "role": "sign",
                    "sign": {"marker": "XH", "scope": "cohort:H-SW",
                             "expect_empty": true}}]}
      ]
    }
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Line:
    index: int  # 1-based physical line position inside its roll/template
    raw: bytes
    role: str = "parcel"  # "parcel" or "sign"
    sign: dict[str, Any] | None = None
    facts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def hex(self) -> str:
        return self.raw.hex()

    @classmethod
    def from_dict(cls, obj: Any, index: int) -> "Line":
        if isinstance(obj, str):
            return cls(index=index, raw=bytes.fromhex(obj))
        return cls(
            index=int(obj.get("index", index)),
            raw=bytes.fromhex(obj["hex"]),
            role=obj.get("role", "parcel"),
            sign=obj.get("sign"),
            facts=list(obj.get("facts", [])),
        )


@dataclass
class Block:
    """A repeated record block (compressed large-roll delivery)."""

    id: str
    template: list[Line]
    repeats: int

    @property
    def logical_length(self) -> int:
        return len(self.template) * self.repeats


@dataclass
class Roll:
    id: str
    machine: str
    shift: str | None = None
    lines: list[Line] = field(default_factory=list)
    block: Block | None = None
    note: str | None = None

    @property
    def is_block(self) -> bool:
        return self.block is not None

    def template_lines(self) -> list[Line]:
        return self.block.template if self.block is not None else self.lines


@dataclass
class Cohort:
    id: str
    rolls: list[str]
    h_line: int  # 1-based line carrying the shared shift-H sign in each roll
    machine: str | None = None
    shift: str | None = None
    raw_match: bool = True


@dataclass
class Package:
    name: str
    machine_layouts: dict[str, list[str]]
    cohorts: list[Cohort]
    rolls: list[Roll]
    source_path: Path | None = None

    def roll_by_id(self, roll_id: str) -> Roll:
        for roll in self.rolls:
            if roll.id == roll_id:
                return roll
        raise KeyError(roll_id)

    def allowed_versions(self, machine: str) -> list[str]:
        return list(self.machine_layouts.get(machine, ["A", "B"]))


def cells_from_binary(path: str | Path, cell_width: int = 4) -> list[bytes]:
    """Read a raw roll file of newline-terminated fixed-width cells.

    Each physical line contributes its first ``cell_width`` bytes (the A/B
    four-byte cell).  Empty lines (after stripping CR/LF) are skipped; lines
    containing only spaces are kept as cells so a genuine blank record is
    preserved.
    """
    data = Path(path).read_bytes()
    cells: list[bytes] = []
    for raw_line in data.split(b"\n"):
        line = raw_line.rstrip(b"\r")
        if len(line) == 0:
            continue
        cells.append(bytes(line[:cell_width]).ljust(cell_width, b" ") if len(line) < cell_width else bytes(line[:cell_width]))
    return cells


def load_package(path: str | Path) -> Package:
    """Load a recovery package from a JSON file (or a directory containing
    ``package.json``)."""
    p = Path(path)
    if p.is_dir():
        p = p / "package.json"
    data = json.loads(p.read_text(encoding="utf-8"))

    machine_layouts: dict[str, list[str]] = {
        str(m): [str(v) for v in versions]
        for m, versions in data.get("machine_layouts", {}).items()
    }

    cohorts = [
        Cohort(
            id=str(c["id"]),
            rolls=[str(r) for r in c["rolls"]],
            h_line=int(c["h_line"]),
            machine=c.get("machine"),
            shift=c.get("shift"),
            raw_match=bool(c.get("raw_match", True)),
        )
        for c in data.get("cohorts", [])
    ]

    rolls: list[Roll] = []
    for r in data.get("rolls", []):
        lines = [Line.from_dict(item, i + 1) for i, item in enumerate(r.get("lines", []))]
        block = None
        if "block" in r and r["block"] is not None:
            b = r["block"]
            template = [Line.from_dict(item, i + 1) for i, item in enumerate(b["lines"])]
            block = Block(
                id=str(b.get("id", f"{r['id']}-block")),
                template=template,
                repeats=int(b["repeats"]),
            )
        rolls.append(
            Roll(
                id=str(r["id"]),
                machine=str(r["machine"]),
                shift=r.get("shift"),
                lines=lines,
                block=block,
                note=r.get("note"),
            )
        )

    return Package(
        name=str(data.get("name", p.stem)),
        machine_layouts=machine_layouts,
        cohorts=cohorts,
        rolls=rolls,
        source_path=p,
    )
