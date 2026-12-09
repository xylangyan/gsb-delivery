"""Native decoder probes for complete candidate values.

For every candidate and representation:

* the *owning* member's decoder in every generation that owns the candidate's
  label must accept it and produce its declared real class;
* every generation's declared *union* decoder must accept it and select the
  owning member's real class for that generation;
* all owning read-backs must agree on every commonly declared position.

Non-owning single-type decoders are not required to accept a label they do not
own; the union requirement covers cross-member selection.  A shared display
label never stands in for the real class: the probe records the actual class
returned.

When a declaration's approved label differs from its runtime tag, candidates
built from the approved label are allowed to miss their own class decoder; the
union result then reports the label/selection failure explicitly.
"""

from __future__ import annotations

from typing import Any

import msgspec

from .model import Candidate, Failure, Readback, Site
from .values import canonical, first_difference

PROTOCOLS = {
    "json": (msgspec.json.Encoder, msgspec.json.Decoder),
    "msgpack": (msgspec.msgpack.Encoder, msgspec.msgpack.Decoder),
}


def encode(protocol: str, value) -> bytes:
    encoder_cls, _ = PROTOCOLS[protocol]
    return encoder_cls().encode(value)


def decoder(protocol: str, typ):
    _, decoder_cls = PROTOCOLS[protocol]
    return decoder_cls(typ)


def union_at(site: Site, version: str | None) -> type:
    classes = [member.generation(version).cls for member in site.members]
    union = classes[0]
    for cls in classes[1:]:
        union = union | cls
    return union


def _candidate_label(candidate: Candidate) -> Any:
    if isinstance(candidate.value, list) and candidate.value:
        return candidate.value[0]
    return None


def _tag_equal(a, b) -> bool:
    return type(a) is type(b) and a == b


def probe(site: Site) -> tuple[list[Readback], list[Failure]]:
    reads: list[Readback] = []
    failures: list[Failure] = []
    if not site.candidates:
        failures.append(
            Failure(
                "candidate",
                "no whole-value candidates supplied; declaration summaries "
                "alone can never prove compatibility",
                site=site.name,
            )
        )
        return reads, failures

    versions = site.versions
    unions = {}
    for version in versions:
        for protocol in site.representations:
            try:
                unions[(version, protocol)] = decoder(
                    protocol, union_at(site, version)
                )
            except TypeError as exc:
                failures.append(
                    Failure(
                        "union",
                        f"{protocol} union decoder for {version} rejected: {exc}",
                        site=site.name,
                    )
                )

    for candidate in site.candidates:
        protocols = (
            site.representations
            if candidate.protocol is None
            else (candidate.protocol,)
        )
        owner = site.member(candidate.member)
        for protocol in protocols:
            try:
                buf = encode(protocol, candidate.value)
            except Exception as exc:
                failures.append(
                    Failure(
                        "encode",
                        f"{candidate.source!r} is not encodable as a whole "
                        f"value: {exc}",
                        site=site.name,
                        member=candidate.member,
                        candidate=candidate.source,
                    )
                )
                continue
            _probe_owner(
                site, candidate, owner, protocol, buf, versions, reads, failures
            )
            _probe_unions(
                site, candidate, owner, protocol, buf, versions, unions, reads, failures
            )
    return reads, failures


def _probe_owner(site, candidate, owner, protocol, buf, versions, reads, failures):
    label = _candidate_label(candidate)
    reference = None
    for gen in owner.generations:
        if not _tag_equal(label, gen.runtime_tag):
            # This generation's class does not own the label; its decoder is
            # allowed to reject it and the union check covers selection.
            continue
        try:
            obj = decoder(protocol, gen.cls).decode(buf)
        except (msgspec.ValidationError, msgspec.DecodeError) as exc:
            read = Readback(
                site=site.name,
                member=owner.name,
                version=gen.version,
                protocol=protocol,
                candidate=candidate.source,
                role="native",
                ok=False,
                cls=gen.cls.__qualname__,
                display=gen.spec.display,
                error=str(exc),
                bytes_len=len(buf),
            )
            reads.append(read)
            failures.append(
                Failure(
                    "decode",
                    f"{candidate.source!r}: the owning native decoder "
                    f"{gen.spec.display} ({gen.version}) rejected "
                    f"{protocol} bytes: {exc}",
                    site=site.name,
                    member=owner.name,
                    candidate=candidate.source,
                    versions=(candidate.source_version, gen.version),
                )
            )
            continue

        value = canonical(obj)
        reads.append(
            Readback(
                site=site.name,
                member=owner.name,
                version=gen.version,
                protocol=protocol,
                candidate=candidate.source,
                role="native",
                ok=True,
                cls=gen.cls.__qualname__,
                display=gen.spec.display,
                value=value,
                bytes_len=len(buf),
            )
        )
        if type(obj) is not gen.cls:
            failures.append(
                Failure(
                    "type",
                    f"{candidate.source!r}: decoder for {gen.spec.display} "
                    f"({gen.version}) produced {type(obj).__qualname__}, not "
                    f"its declared class {gen.cls.__qualname__}",
                    site=site.name,
                    member=owner.name,
                    candidate=candidate.source,
                    versions=(gen.version,),
                    expected=gen.cls.__qualname__,
                    actual=type(obj).__qualname__,
                )
            )
        if gen.version == candidate.source_version:
            reference = value
        elif reference is not None:
            diff = first_difference(reference, value, gen.spec)
            if diff is not None:
                where, exp, act = diff
                failures.append(
                    Failure(
                        "value",
                        f"{candidate.source!r}: the same {protocol} bytes are "
                        f"read as a different real value by {gen.spec.display} "
                        f"({gen.version})",
                        site=site.name,
                        member=owner.name,
                        candidate=candidate.source,
                        versions=(candidate.source_version, gen.version),
                        expected=exp,
                        actual=act,
                        path=where,
                    )
                )
    _ = versions


def _probe_unions(
    site, candidate, owner, protocol, buf, versions, unions, reads, failures
):
    label = _candidate_label(candidate)
    for version in versions:
        union = unions.get((version, protocol))
        if union is None:
            continue
        target = owner.generation(version)
        try:
            obj = union.decode(buf)
        except (msgspec.ValidationError, msgspec.DecodeError) as exc:
            reads.append(
                Readback(
                    site=site.name,
                    member=owner.name,
                    version=version,
                    protocol=protocol,
                    candidate=candidate.source,
                    role="union",
                    ok=False,
                    cls="",
                    display=target.spec.display,
                    error=str(exc),
                    bytes_len=len(buf),
                )
            )
            failures.append(
                Failure(
                    "union_decode",
                    f"{candidate.source!r}: the {version} union decoder rejected "
                    f"{protocol} bytes: {exc}",
                    site=site.name,
                    member=owner.name,
                    candidate=candidate.source,
                    versions=(candidate.source_version, version),
                )
            )
            continue

        value = canonical(obj)
        reads.append(
            Readback(
                site=site.name,
                member=owner.name,
                version=version,
                protocol=protocol,
                candidate=candidate.source,
                role="union",
                ok=True,
                cls=type(obj).__qualname__,
                display=target.spec.display,
                value=value,
                bytes_len=len(buf),
            )
        )
        if type(obj) is not target.cls:
            failures.append(
                Failure(
                    "selection",
                    f"{candidate.source!r}: the {version} union decoded label "
                    f"{label!r} as {type(obj).__qualname__}, expected "
                    f"{target.cls.__qualname__}",
                    site=site.name,
                    member=owner.name,
                    candidate=candidate.source,
                    versions=(candidate.source_version, version),
                    expected=target.cls.__qualname__,
                    actual=type(obj).__qualname__,
                    path="$[0]",
                )
            )
    _ = versions
