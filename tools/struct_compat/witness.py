"""Shortest common-witness selection.

A witness is eligible only when it is a whole nested value that (a) every
required native decoder accepted, and (b) all of them read back the same real
value at every commonly declared position.  Decode success alone is not enough:
the same bytes can silently mean different values through changed defaults.

Size is the encoded length over the site's representations, ties broken by the
value's repr length and then the source name.
"""

from __future__ import annotations

from .model import Candidate, Readback, Site
from .probe import encode
from .values import first_difference


def _table(reads: list[Readback]) -> dict[tuple, Readback]:
    return {read.key: read for read in reads}


def _size(site: Site, value) -> int:
    total = 0
    for protocol in site.representations:
        try:
            total += len(encode(protocol, value))
        except Exception:
            return 1 << 30
    return total


def _opens_everywhere(candidate: Candidate, site: Site, table: dict) -> bool:
    owner = site.member(candidate.member)
    for protocol in site.representations:
        reference = None
        for gen in owner.generations:
            read = table.get(
                (owner.name, gen.version, protocol, candidate.source, "native")
            )
            if read is None or not read.ok:
                return False
            if reference is None:
                reference = read.value
            else:
                diff = first_difference(reference, read.value, gen.spec)
                if diff is not None:
                    return False
        for version in site.versions:
            read = table.get(
                (owner.name, version, protocol, candidate.source, "union")
            )
            if read is None or not read.ok:
                return False
            if reference is not None:
                gen = owner.generation(version)
                diff = first_difference(reference, read.value, gen.spec)
                if diff is not None:
                    return False
    return True


def shortest(site: Site, reads: list[Readback]) -> Candidate | None:
    table = _table(reads)
    eligible = [c for c in site.candidates if _opens_everywhere(c, site, table)]
    if not eligible:
        return None
    return min(
        eligible,
        key=lambda c: (_size(site, c.value), len(repr(c.value)), c.source),
    )


def shortest_per_member(site: Site, reads: list[Readback]) -> dict[str, Candidate]:
    table = _table(reads)
    out = {}
    for member in site.members:
        eligible = [
            c
            for c in site.candidates
            if c.member == member.name and _opens_everywhere(c, site, table)
        ]
        if eligible:
            out[member.name] = min(
                eligible,
                key=lambda c: (_size(site, c.value), len(repr(c.value)), c.source),
            )
    return out
