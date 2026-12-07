from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional


@dataclass
class SmallOrder:
    """Three recorded rounds without a wrapper element."""

    class Meta:
        name = "smallOrder"

    code: list[str] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "anchor": True,
            "sequence": 1,
        },
    )
    measure: list[Optional[Decimal]] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "nillable": True,
            "sequence": 1,
        },
    )
    note: list[Optional[str]] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "sequence": 1,
        },
    )


@dataclass
class MultiGroup:
    """Two sequence groups interleaved in the same document."""

    class Meta:
        name = "multiGroup"

    code: list[str] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "anchor": True,
            "sequence": 1,
        },
    )
    measure: list[Optional[int]] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "nillable": True,
            "sequence": 1,
        },
    )
    tag: list[str] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "anchor": True,
            "sequence": 2,
        },
    )
    other: list[Optional[int]] = field(
        default_factory=list,
        metadata={
            "type": "Element",
            "nillable": True,
            "sequence": 2,
        },
    )
