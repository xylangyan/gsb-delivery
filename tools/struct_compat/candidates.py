"""Generate complete nested candidates from live schemas.

Every candidate is a whole value.  For each generation we produce candidates
under the generation's *runtime* label and, when it differs, under the label its
declaration summary approves.  That second form is the important one: two
subtypes can display the same approved label while their runtime tags point at
different real classes, or a runtime tag can fail to select the class the
declaration promised.

Shape classes include full values, the minimal required prefix, every trailing
omission, an explicit null in each optional position that admits one, a nested
Struct replaced by its required-only payload, and an empty payload.
"""

from __future__ import annotations

from typing import Any

import msgspec

from .model import Candidate, Member, StructSpec

_DEPTH = 3


def sample_scalar(annotation, seed: int, depth: int = _DEPTH) -> Any:
    mi = msgspec.inspect
    if isinstance(annotation, mi.IntType):
        return seed
    if isinstance(annotation, mi.FloatType):
        return float(seed) + 0.25
    if isinstance(annotation, mi.BoolType):
        return bool(seed % 2)
    if isinstance(annotation, mi.NoneType):
        return None
    if isinstance(annotation, mi.StrType):
        return f"s{seed}"
    if isinstance(annotation, mi.BytesType):
        return f"b{seed}".encode()
    if isinstance(annotation, mi.EnumType):
        values = list(annotation.cls)
        return values[seed % len(values)] if values else seed
    if isinstance(annotation, mi.UnionType):
        real = [
            t
            for t in annotation.types
            if not isinstance(t, (mi.NoneType, mi.AnyType))
        ]
        return sample_scalar(real[0], seed, depth) if real else None
    if isinstance(annotation, mi.ListType):
        return (
            [sample_scalar(annotation.item_type, seed + 1, depth - 1)]
            if depth > 0
            else []
        )
    if isinstance(annotation, mi.SetType):
        return (
            [sample_scalar(annotation.item_type, seed + 1, depth - 1)]
            if depth > 0
            else []
        )
    if isinstance(annotation, mi.DictType):
        return {"k": sample_scalar(annotation.value_type, seed + 1, depth)}
    if isinstance(annotation, mi.StructType):
        return sample_struct(annotation.cls, seed + 1, depth - 1)
    return seed


def sample_struct(cls: type, seed: int = 0, depth: int = _DEPTH) -> Any:
    """A complete nested value for a Struct, honouring array_like."""
    config = cls.__struct_config__
    info = msgspec.inspect.type_info(cls)
    if not config.array_like:
        return {
            field.encode_name: sample_scalar(field.type, seed + index, depth)
            for index, field in enumerate(info.fields)
        }
    values = [
        sample_scalar(field.type, seed + index, depth)
        for index, field in enumerate(info.fields)
    ]
    if config.tag is None:
        return values
    return [config.tag, *values]


def _struct_annotation(annotation):
    """The Struct class reachable from an annotation, if any."""
    mi = msgspec.inspect
    if isinstance(annotation, mi.StructType):
        return annotation.cls
    if isinstance(annotation, mi.UnionType):
        for option in annotation.types:
            found = _struct_annotation(option)
            if found is not None:
                return found
    if isinstance(annotation, mi.Metadata):
        return _struct_annotation(annotation.type)
    return None


def nested_minimal(annotation, seed: int) -> Any:
    """A nested Struct value with only its required prefix.

    Used as a whole-field replacement so nested trailing defaults are actually
    exercised; checking only fully populated nested values hides them.
    """
    cls = _struct_annotation(annotation)
    if cls is None:
        return None
    config = cls.__struct_config__
    info = msgspec.inspect.type_info(cls)
    spec_fields = info.fields
    field_names = cls.__struct_fields__
    defaults = cls.__struct_defaults__
    npos = len(field_names) - len(defaults)
    required = len(field_names)
    for index in range(len(field_names) - 1, npos - 1, -1):
        if defaults[index - npos] is msgspec.NODEFAULT:
            break
        required = index
    values = [
        sample_scalar(spec_fields[i].type, seed + i)
        for i in range(min(required, len(spec_fields)))
    ]
    if config.array_like:
        if config.tag is None:
            return values
        return [config.tag, *values]
    return {
        spec_fields[i].encode_name: values[i]
        for i in range(len(values))
    }


def _allows_none(annotation) -> bool:
    mi = msgspec.inspect
    if isinstance(annotation, mi.NoneType):
        return True
    if isinstance(annotation, mi.UnionType):
        return any(isinstance(t, mi.NoneType) for t in annotation.types)
    return False


def _build(label, fields: list[Any]) -> Any:
    if label is None:
        return list(fields)
    return [label, *fields]


def _candidates_for_label(
    member: Member, generation, label, seed: int
) -> tuple[Candidate, ...]:
    spec: StructSpec = generation.spec
    full = [
        sample_scalar(field.annotation, seed + index)
        for index, field in enumerate(spec.fields)
    ]
    minimum = max(spec.min_items, 0)
    kind = "approved" if label != spec.runtime_tag else "runtime"
    out: list[Candidate] = []

    def add(shape: str, fields: list[Any]):
        out.append(
            Candidate(
                source=f"{member.name}/{generation.version}:{kind}:{shape}",
                member=member.name,
                value=_build(label, fields),
                source_version=generation.version,
            )
        )

    add("full", list(full))
    if minimum < len(full):
        add("minimal", full[:minimum])
    for cut in range(1, len(full) - minimum + 1):
        add(f"omit{cut}", full[: len(full) - cut])

    for index in range(len(full)):
        if _allows_none(spec.fields[index].annotation):
            explicit = list(full)
            explicit[index] = None
            add(f"null@{index}", explicit)

    # Replace one nested Struct at a time with its minimal (required-only)
    # payload.  This exercises nested trailing defaults inside a whole value.
    for index in range(len(full)):
        minimal = nested_minimal(spec.fields[index].annotation, seed + index)
        if minimal is None:
            continue
        nested = list(full)
        nested[index] = minimal
        add(f"nested-min@{index}", nested)

    add("empty", [])
    return tuple(out)


def member_candidates(
    member: Member, generation, *, seed: int = 0
) -> tuple[Candidate, ...]:
    """Whole-value candidates for one concrete generation."""
    labels = {generation.runtime_tag, generation.tag}
    labels.discard(None)
    out: list[Candidate] = []
    for index, label in enumerate(sorted(labels, key=repr)):
        out.extend(_candidates_for_label(member, generation, label, seed + index))
    return tuple(out)


def candidates_across_generations(member: Member) -> tuple[Candidate, ...]:
    """Candidate sets from every generation of one member."""
    out: list[Candidate] = []
    for index, generation in enumerate(member.generations):
        out.extend(member_candidates(member, generation, seed=index * 100))
    return tuple(out)
