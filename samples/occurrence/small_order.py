"""Small three-round sample for the occurrence-aware XML mode."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional


@dataclass
class SmallOrder:
    class Meta:
        name = "smallOrder"

    code: list[str] = field(
        default_factory=list,
        metadata={"type": "Element", "anchor": True, "sequence": 1},
    )
    measure: list[Optional[Decimal]] = field(
        default_factory=list,
        metadata={"type": "Element", "nillable": True, "sequence": 1},
    )
    note: list[Optional[str]] = field(
        default_factory=list,
        metadata={"type": "Element", "sequence": 1},
    )
