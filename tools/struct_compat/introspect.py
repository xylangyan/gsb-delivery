"""Extract wire facts from live msgspec Struct types."""

from __future__ import annotations

from typing import Any

import msgspec
import msgspec.inspect as mi

from .model import FieldInfo, Generation, StructSpec


def _default_at(cls: type, index: int) -> tuple[Any, Any, bool]:
    """``(default, factory, has_default)`` for one positional field."""
    npos = len(cls.__struct_fields__) - len(cls.__struct_defaults__)
    if index < npos:
        return None, None, False
    obj = cls.__struct_defaults__[index - npos]
    if isinstance(obj, msgspec._core.Factory):
        return None, obj.factory, True
    if obj is msgspec.NODEFAULT:
        return None, None, False
    return obj, None, True


def spec_of(cls: type) -> StructSpec:
    """Build a ``StructSpec`` from a live Struct class."""
    if not isinstance(cls, msgspec.StructMeta):
        raise TypeError(f"{cls!r} is not a Struct type")
    config = cls.__struct_config__
    if not config.array_like:
        raise ValueError(
            f"{cls.__qualname__} is not array_like=True; this checker targets "
            "array-style Struct declarations"
        )
    tag = config.tag
    if tag is not None and (isinstance(tag, bool) or not isinstance(tag, (str, int))):
        raise TypeError(f"{cls.__qualname__} has a non str/int tag {tag!r}")

    info = mi.type_info(cls)
    if not isinstance(info, mi.StructType):
        raise TypeError(f"{cls!r} did not inspect as a StructType")

    fields = []
    for index, (name, encode_name) in enumerate(
        zip(cls.__struct_fields__, cls.__struct_encode_fields__)
    ):
        _, _, has_default = _default_at(cls, index)
        fields.append(
            FieldInfo(
                name=name,
                encode_name=encode_name,
                annotation=info.fields[index].type,
                required=not has_default,
            )
        )

    n_trailing = 0
    for field in reversed(fields):
        if field.required:
            break
        n_trailing += 1

    return StructSpec(
        cls=cls,
        module=getattr(cls, "__module__", "") or "",
        qualname=getattr(cls, "__qualname__", repr(cls)),
        fields=tuple(fields),
        runtime_tag=tag,
        tag_field=config.tag_field,
        array_like=True,
        forbid_unknown_fields=config.forbid_unknown_fields,
        n_trailing_defaults=n_trailing,
    )


def generation(
    version: str, cls: type, approved_tag: str | int | None = None
) -> Generation:
    """Bind a live class to a release version and an approved label."""
    return Generation(version=version, spec=spec_of(cls), approved_tag=approved_tag)


def signature(gen: Generation) -> tuple:
    """What a declaration summary would compare: labels, names, and length."""
    return (
        tuple((f.name, f.encode_name) for f in gen.spec.fields),
        gen.spec.nfields,
        gen.tag,
        gen.spec.tag_field,
        gen.spec.array_like,
    )
