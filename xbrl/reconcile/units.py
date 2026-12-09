"""Canonical XBRL unit signatures and addability rules.

A unit is either a single measure (``<xbrli:measure>``) or a divide unit with
numerator and denominator measures (``usd/shares``).  Facts can only be added
when their unit signatures are the same dimensional expression; a ratio unit
with a divisor is never mixed into a plain currency total.
"""

from __future__ import annotations

from dataclasses import dataclass

XBRLI_NS = "http://www.xbrl.org/2003/instance"
ISO4217_NS = "http://www.xbrl.org/2003/iso4217"


def canonical_measure(qname: str, ns_map: dict[str, str] | None = None) -> str:
    """Turn a prefixed measure QName into a stable ``namespace|local`` token."""
    qname = qname.strip()
    if ":" in qname:
        prefix, local = qname.split(":", 1)
        namespace = (ns_map or {}).get(prefix)
        if namespace:
            return f"{namespace}|{local}"
        return f"prefix:{prefix}|{local}"
    return f"|{qname}"


def display_measure(qname: str) -> str:
    return qname.strip()


@dataclass(frozen=True)
class UnitSignature:
    """Canonical identity of an XBRL unit, including any divisor."""

    unit_id: str | None
    kind: str  # "simple" | "divide"
    measures: tuple[str, ...]
    numerator: tuple[str, ...] = ()
    denominator: tuple[str, ...] = ()
    display: str = ""

    @property
    def key(self) -> str:
        if self.kind == "divide":
            num = ",".join(sorted(self.numerator))
            den = ",".join(sorted(self.denominator))
            return f"div[{num}]/[{den}]"
        return f"unit[{','.join(sorted(self.measures))}]"

    @property
    def has_divisor(self) -> bool:
        return self.kind == "divide" and bool(self.denominator)

    def is_addable_with(self, other: UnitSignature) -> bool:
        """True when two facts with these units may be summed directly."""
        return self.key == other.key

    def to_dict(self) -> dict[str, object]:
        return {
            "unit_id": self.unit_id,
            "kind": self.kind,
            "measures": list(self.measures),
            "numerator": list(self.numerator),
            "denominator": list(self.denominator),
            "display": self.display,
            "key": self.key,
            "has_divisor": self.has_divisor,
        }


def simple_unit(unit_id: str | None, measure_qname: str, ns_map: dict[str, str] | None = None) -> UnitSignature:
    canonical = canonical_measure(measure_qname, ns_map)
    return UnitSignature(unit_id=unit_id, kind="simple", measures=(canonical,), display=display_measure(measure_qname))


def divide_unit(
    unit_id: str | None,
    numerator_qnames: list[str],
    denominator_qnames: list[str],
    ns_map: dict[str, str] | None = None,
) -> UnitSignature:
    numerator = tuple(sorted(canonical_measure(item, ns_map) for item in numerator_qnames))
    denominator = tuple(sorted(canonical_measure(item, ns_map) for item in denominator_qnames))
    display = "/".join([*numerator_qnames, *[f"/{item}" for item in denominator_qnames]])
    return UnitSignature(
        unit_id=unit_id,
        kind="divide",
        measures=(*numerator, *denominator),
        numerator=numerator,
        denominator=denominator,
        display=display,
    )


def signature_from_key(key: str, display: str = "") -> UnitSignature:
    """Reconstruct a signature from its canonical key (used when loading stores)."""
    if key.startswith("div["):
        inside = key[4:]
        num_part, den_part = inside.split("]/[", 1)
        numerator = tuple(item for item in num_part.strip("]").split(",") if item)
        denominator = tuple(item for item in den_part.strip("]").split(",") if item)
        return UnitSignature(None, "divide", (*numerator, *denominator), numerator, denominator, display)
    measures = tuple(item for item in key.removeprefix("unit[").rstrip("]").split(",") if item)
    return UnitSignature(None, "simple", measures, display=display)


def unit_family(signature: UnitSignature) -> str:
    """Coarse semantic family used in reports (currency / shares / ratio / other)."""
    all_measures = set(signature.measures)
    if any(ISO4217_NS in measure for measure in all_measures):
        if signature.has_divisor:
            return "currency-per-denominator"
        return "currency"
    if any(XBRLI_NS in measure and measure.endswith("|shares") for measure in all_measures):
        return "shares"
    if signature.has_divisor:
        return "composite-ratio"
    return "other"
