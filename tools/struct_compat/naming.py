"""Stable identifiers and schema factories for tests and fixtures."""

from __future__ import annotations

import hashlib
import itertools
import json

import msgspec

_counter = itertools.count()


def unique_name(base: str) -> str:
    return f"{base}_{next(_counter)}"


def fingerprint(value) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def define(
    name: str,
    fields,
    *,
    tag: str | int,
    module: str,
    array_like: bool = True,
    forbid_unknown_fields: bool = False,
    tag_field: str | None = None,
):
    """Create a real msgspec Struct generation.

    ``fields`` accepts ``(name, type)``, ``(name, type, default)``, and
    ``(name, type, default, msgspec.field(...))`` tuples.
    """
    kwargs = {"tag": tag, "array_like": array_like, "module": module}
    if forbid_unknown_fields:
        kwargs["forbid_unknown_fields"] = True
    if tag_field is not None:
        kwargs["tag_field"] = tag_field
    return msgspec.defstruct(name, fields, **kwargs)
