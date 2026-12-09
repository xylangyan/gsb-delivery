"""Structural checks that complement, but never replace, decoding."""

from __future__ import annotations

import msgspec

from .model import Failure, Generation, Site


def _kind(annotation) -> str:
    mi = msgspec.inspect
    if isinstance(annotation, mi.IntType):
        return "int"
    if isinstance(annotation, mi.FloatType):
        return "float"
    if isinstance(annotation, mi.BoolType):
        return "bool"
    if isinstance(annotation, mi.NoneType):
        return "null"
    if isinstance(annotation, mi.StrType):
        return "str"
    if isinstance(annotation, (mi.ListType, mi.TupleType, mi.VarTupleType)):
        return "array"
    if isinstance(annotation, (mi.DictType, mi.StructType, mi.TypedDictType)):
        return "object"
    if isinstance(annotation, mi.UnionType):
        return "|".join(sorted({_kind(t) for t in annotation.types}))
    return "other"


def check_generations(
    site: Site, gen_a: Generation, gen_b: Generation
) -> list[Failure]:
    """Cheap declaration checks between two generations of one member."""
    failures = []
    a, b = gen_a.spec, gen_b.spec
    if a.array_like != b.array_like:
        failures.append(
            Failure(
                "shape",
                "generations mix array_like and mapping Structs",
                site=site.name,
                member=gen_a.spec.qualname,
                versions=(gen_a.version, gen_b.version),
            )
        )
    if a.tag_field != b.tag_field:
        failures.append(
            Failure(
                "tag_field",
                f"tag_field changed {a.tag_field!r} -> {b.tag_field!r}",
                site=site.name,
                member=gen_a.spec.qualname,
                versions=(gen_a.version, gen_b.version),
            )
        )
    common = min(a.nfields, b.nfields)
    for index in range(common):
        fa, fb = a.fields[index], b.fields[index]
        if fa.encode_name != fb.encode_name:
            failures.append(
                Failure(
                    "layout",
                    f"position {index} renamed {fa.encode_name!r} -> "
                    f"{fb.encode_name!r}",
                    site=site.name,
                    versions=(gen_a.version, gen_b.version),
                    path=f"$[{index + 1}]",
                )
            )
        kind_a, kind_b = _kind(fa.annotation), _kind(fb.annotation)
        if kind_a != kind_b:
            failures.append(
                Failure(
                    "type",
                    f"position {index} changes kind {kind_a} -> {kind_b}",
                    site=site.name,
                    versions=(gen_a.version, gen_b.version),
                    path=f"$[{index + 1}]",
                )
            )
    if b.nfields > a.nfields:
        appended = [f.encode_name for f in b.fields[a.nfields :] if f.required]
        if appended:
            failures.append(
                Failure(
                    "required_append",
                    "appended required fields break older payloads: "
                    + ", ".join(appended),
                    site=site.name,
                    versions=(gen_a.version, gen_b.version),
                )
            )
    elif a.nfields > b.nfields:
        removed = [f.encode_name for f in a.fields[b.nfields :] if f.required]
        if removed:
            failures.append(
                Failure(
                    "required_remove",
                    "removed required fields leave newer decoders unable to "
                    "accept older payloads: " + ", ".join(removed),
                    site=site.name,
                    versions=(gen_a.version, gen_b.version),
                )
            )
    return failures


def check_union(site: Site) -> list[Failure]:
    """Declaration checks across distinct members."""
    failures = []
    tags = [(type(m.approved_tag).__name__, m.approved_tag) for m in site.members]
    if len(set(tags)) != len(tags):
        failures.append(
            Failure(
                "tag_collision",
                "approved tags collide; msgspec cannot distinguish the real "
                "subtypes",
                site=site.name,
                member=",".join(m.name for m in site.members),
            )
        )
    fields = {m.current.spec.tag_field for m in site.members}
    if len(fields) > 1:
        failures.append(
            Failure(
                "tag_field",
                "members disagree on tag_field",
                site=site.name,
                member=",".join(m.name for m in site.members),
            )
        )
    return failures
