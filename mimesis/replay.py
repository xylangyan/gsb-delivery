"""Deterministic, field-isolated replay of schema pages.

The regular :class:`~mimesis.schema.Schema` and
:class:`~mimesis.builder.SchemaBuilder` draw values from one sequential random
stream.  That is convenient for one-shot generation, but it makes values depend
on how many fields were declared before a field, on the order in which rows are
generated, and on whether a page is generated in one go or in shards.

:class:`ReplaySchema` takes the opposite approach: every value is derived from
the caller-supplied stable identifiers for the table, the row and the field,
together with the input version and the replay seed.  As a result:

* field declaration order does not matter;
* sharding or resuming from an arbitrary row does not change existing values;
* adding unrelated fields leaves existing values untouched;
* two display columns with the same name stay independent because their
  :attr:`ReplayField.field_id` is used as the actual identity;
* replay never reseeds or otherwise touches the global provider seed.

Derived fields must declare the fields they use explicitly.  Declarations are
validated before a single value is generated, so a circular declaration raises
:class:`~mimesis.exceptions.ReplayCycleError` without returning a partial page.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from mimesis.exceptions import (
    ReplayCycleError,
    ReplayDeclarationError,
    ReplayFieldError,
)
from mimesis.locales import Locale
from mimesis.random import Random
from mimesis.schema import Field
from mimesis.types import MissingSeed


if TYPE_CHECKING:
    from collections.abc import Iterator

    from mimesis.types import Seed


__all__ = [
    "Replay",
    "ReplayColumnGroup",
    "ReplayContext",
    "ReplayField",
    "ReplayPage",
    "ReplayRow",
    "ReplaySchema",
    "ReplayTable",
    "SchemaReplay",
    "derive",
    "display",
    "nested",
    "provided",
]

_UNSET: Final = object()

Derive = Callable[..., Any]
Provider = str | Callable[..., Any]


class _FieldFactory:
    """Deferred field declaration used by the module-level helpers.

    Factories carry defaults, while ``ReplaySchema.field`` may still supply
    or override ``name``, ``path`` and other declaration attributes.
    """

    __slots__ = ("attributes",)

    def __init__(self, **attributes: Any) -> None:
        self.attributes = attributes

    def __call__(self, field_id: str) -> ReplayField:
        """Build the field declaration for an identity."""
        return ReplayField(field_id, **self.attributes)


def _merge_factory(
    factory: _FieldFactory,
    field_id: str,
    **overrides: Any,
) -> ReplayField:
    """Merge factory defaults with explicit declaration arguments.

    ``overrides`` is the keyword set from ``ReplaySchema.field``.  Its
    ``kw`` entry carries arbitrary provider arguments.
    """
    attributes = dict(factory.attributes)
    provider_kwargs = overrides.pop("kw", None) or {}

    for key in ("name", "path", "count", "version"):
        value = overrides.get(key)
        if value is not None:
            attributes[key] = value

    key_function = overrides.get("key")
    if key_function is not None:
        attributes["key"] = key_function

    depends_on = overrides.get("depends_on")
    if depends_on:
        attributes["depends_on"] = tuple(depends_on)

    attributes.update(provider_kwargs)

    return ReplayField(field_id, **attributes)


def provided(
    provider: Provider,
    *,
    name: str | None = None,
    key: Callable[..., Any] | None = None,
    path: str | None = None,
    **kwargs: Any,
) -> _FieldFactory:
    """Build a field factory for a provider-backed column.

    Example::

        table.field("id", provided("increment"))
    """
    return _FieldFactory(
        provider=provider,
        name=name,
        key=key,
        path=path,
        **kwargs,
    )


def derive(
    function: Derive,
    *,
    name: str | None = None,
    depends_on: Sequence[str | ReplayField] = (),
    path: str | None = None,
) -> _FieldFactory:
    """Build a field factory for a derived column.

    Example::

        table.field(
            "total",
            derive(lambda ctx: ctx["price"] * ctx["quantity"],
                   depends_on=["price", "quantity"]),
        )
    """
    return _FieldFactory(
        derive=function,
        name=name,
        depends_on=tuple(depends_on),
        path=path,
    )


def display(
    value: Any,
    *,
    name: str | None = None,
    path: str | None = None,
) -> _FieldFactory:
    """Build a field factory for a constant display column."""
    return _FieldFactory(name=name, path=path, value=value)


def nested(
    schema: ReplaySchema,
    *,
    name: str | None = None,
    path: str | None = None,
    count: int | None = None,
) -> _FieldFactory:
    """Build a field factory for a nested schema column."""
    return _FieldFactory(
        name=name,
        path=path,
        nested=schema,
        count=count,
    )


def _canonical(value: Any) -> Any:
    """Convert a value into a JSON-serializable, deterministic token."""
    if value is MissingSeed:
        return {"__missing_seed__": True}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes__": bytes(value).hex()}
    if isinstance(value, Mapping):
        return {
            "__mapping__": [
                [_canonical(key), _canonical(item)]
                for key, item in sorted(value.items(), key=lambda pair: repr(pair[0]))
            ]
        }
    if isinstance(value, (list, tuple)):
        return {"__sequence__": [_canonical(item) for item in value]}
    return {"__repr__": repr(value)}


def _derive_subseed(**parts: Any) -> int:
    """Derive a stable integer seed from arbitrary identifier parts."""
    payload = json.dumps(
        _canonical(parts),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:16], "big")


def _call_with_context(function: Callable[..., Any], ctx: ReplayContext) -> Any:
    """Call a user function with the arity it declares."""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):  # pragma: no cover - builtins vary
        return function(ctx)

    parameters = list(signature.parameters.values())
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_varargs = any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in parameters
    )

    if has_varargs or len(positional) >= 2:
        return function(ctx, ctx.random)
    if len(positional) == 1:
        return function(ctx)
    return function()


class ReplayColumnGroup(Mapping[str, Any]):
    """Values of several display columns that share the same name.

    The group is keyed by :attr:`ReplayField.field_id`, which is the actual
    field identity.  This avoids silently overwriting one of two columns that
    the caller chose to display under the same name.
    """

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, Any] | None = None) -> None:
        self._values: dict[str, Any] = dict(values or {})

    def add(self, field_id: str, value: Any) -> None:
        """Add a value for a field identity."""
        self._values[field_id] = value

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"ReplayColumnGroup({self._values!r})"


class ReplayField:
    """Declaration of one replay field.

    A field is identified by ``field_id`` and displayed under ``name``.  These
    are intentionally separate: two fields may use the same display name as
    long as their identities differ.

    Exactly one source is expected:

    * ``provider`` -- a provider method name (e.g. ``"word"`` or
      ``"person.name"``) or a callable receiving a :class:`~mimesis.schema.Field`.
    * ``derive`` -- a callable receiving a :class:`ReplayContext`.
    * ``value`` -- a constant value.
    * ``nested`` -- another :class:`ReplaySchema` embedded in this field.
    """

    __slots__ = (
        "count",
        "dependencies",
        "derive",
        "field_id",
        "key",
        "kwargs",
        "name",
        "nested",
        "path",
        "provider",
        "value",
        "version",
    )

    def __init__(
        self,
        field_id: str,
        provider: Provider | None = None,
        name: str | None = None,
        *,
        key: Callable[..., Any] | None = None,
        depends_on: Sequence[str | ReplayField] = (),
        derive: Derive | None = None,
        path: str | None = None,
        value: Any = _UNSET,
        nested: ReplaySchema | None = None,
        count: int | None = None,
        version: str | int | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a replay field declaration.

        :param field_id: Stable field identity supplied by the caller.
        :param provider: Provider method name or callable.
        :param name: Display column name. Defaults to the last path segment.
        :param key: Optional key function applied to provider results.
        :param depends_on: Fields used by ``derive``. Entries may be field
            identities, unique display names, or :class:`ReplayField` objects.
        :param derive: Callable receiving a :class:`ReplayContext`.
        :param path: Dotted output path (e.g. ``"warehouse.name"``).
        :param value: Constant value. Internal sentinel distinguishes it
            from an explicit ``None``.
        :param nested: Nested replay schema.
        :param count: Number of nested rows. When omitted, the nested schema
            is embedded as a single mapping instead of a list.
        :param version: Optional field-level input version.
        :param kwargs: Provider method arguments.
        """
        if not isinstance(field_id, str) or not field_id:
            raise ReplayDeclarationError("field_id must be a non-empty string")

        sources = 0
        if provider is not None:
            sources += 1
        if derive is not None:
            sources += 1
        if nested is not None:
            sources += 1
        if value is not _UNSET:
            sources += 1
        if sources > 1:
            raise ReplayDeclarationError(
                f"Field «{field_id}» declares more than one value source"
            )

        self.field_id = field_id
        self.provider = provider
        self.name = name
        self.key = key
        self.dependencies = tuple(depends_on)
        self.derive = derive
        self.path = path
        self.value = value
        self.nested = nested
        self.count = count
        self.version = version
        self.kwargs = kwargs

    @property
    def display_name(self) -> str:
        """Return the effective display name."""
        if self.name is not None:
            return self.name
        return self.display_path.split(".")[-1]

    @property
    def display_path(self) -> str:
        """Return the effective dotted output path."""
        if self.path is not None:
            return self.path
        if self.name is not None:
            return self.name
        return self.field_id

    def __repr__(self) -> str:
        return f"ReplayField({self.field_id!r}, name={self.display_name!r})"


class ReplayContext(Mapping[str, Any]):
    """Per-field context given to a derived field.

    The context is a read-only mapping.  Lookups prefer the declared
    dependencies and then fall back to unique display names.  Only fields
    declared in ``depends_on`` are exposed to the derivation itself, which
    keeps the dependency graph explicit and deterministic.
    """

    __slots__ = (
        "_field",
        "_random",
        "_row",
        "_schema",
        "_values",
        "dependencies",
        "field_id",
        "index",
        "row_id",
        "seed",
    )

    def __init__(
        self,
        *,
        schema: ReplaySchema,
        field: ReplayField,
        row_id: Any,
        index: int,
        values: Mapping[str, Any],
        dependencies: Mapping[str, Any],
        random: Random,
    ) -> None:
        self._schema = schema
        self._field = field
        self._row = values
        self._values = dependencies
        self._random = random
        self.field_id = field.field_id
        self.row_id = row_id
        self.index = index
        self.seed = schema.seed
        self.dependencies = dict(dependencies)

    @property
    def random(self) -> Random:
        """Return this field's isolated random generator."""
        return self._random

    @property
    def row(self) -> Mapping[str, Any]:
        """Return the dependency values, keyed by field identity."""
        return self._values

    @property
    def display_name(self) -> str:
        """Return the current field's display name."""
        return self._field.display_name

    @property
    def path(self) -> str:
        """Return the current field's output path."""
        return self._field.display_path

    def by_id(self, field_id: str) -> Any:
        """Return a dependency value by field identity."""
        return self._values[field_id]

    def by_name(self, name: str) -> Any:
        """Return a dependency value by unique display name."""
        targets = [
            field_id
            for field_id in self._values
            if self._schema.get_field(field_id).display_name == name
        ]
        if len(targets) != 1:
            raise ReplayFieldError(
                name,
                f"Display name «{name}» does not identify exactly one field",
            )
        return self._values[targets[0]]

    def __getitem__(self, key: str) -> Any:
        if key in self._values:
            return self._values[key]
        return self.by_name(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"ReplayContext(field_id={self.field_id!r}, row_id={self.row_id!r})"


class ReplayRow(dict[str, Any]):
    """A generated row.

    The mapping itself uses display names for a familiar ``list[dict]`` shape.
    Values can additionally be accessed by field identity with
    :meth:`by_id`, which is what makes duplicate display columns unambiguous.

    If two fields intentionally share a display path, that entry becomes a
    :class:`ReplayColumnGroup` keyed by field identity instead of silently
    overwriting the first value.
    """

    def __init__(
        self,
        *args: Any,
        _values: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._by_id: dict[str, Any] = dict(_values or {})

    def by_id(self, field_id: str) -> Any:
        """Return a value by stable field identity."""
        return self._by_id[field_id]

    def get_by_id(self, field_id: str, default: Any = None) -> Any:
        """Return a value by field identity or ``default``."""
        return self._by_id.get(field_id, default)

    def has_id(self, field_id: str) -> bool:
        """Return whether a value exists for a field identity."""
        return field_id in self._by_id

    def by_name(self, name: str) -> Any:
        """Return a value by display name.

        If the name is used by several fields, a
        :class:`ReplayColumnGroup` is returned.
        """
        return self[name]

    @property
    def identity(self) -> Mapping[str, Any]:
        """Return a mapping of field identity to value."""
        return dict(self._by_id)

    def to_dict(self, *, by: str = "name") -> dict[str, Any]:
        """Return a plain dictionary.

        :param by: ``"name"`` for display columns or ``"id"`` for identities.
        """
        if by == "id":
            return dict(self._by_id)
        if by == "name":
            return _plain_copy(self)
        raise ValueError("by must be either 'name' or 'id'")

    def __repr__(self) -> str:
        return f"ReplayRow({dict.__repr__(self)})"


def _plain_copy(value: Any) -> Any:
    """Recursively copy rows/groups into plain containers."""
    if isinstance(value, ReplayColumnGroup):
        return {field_id: _plain_copy(item) for field_id, item in value.items()}
    if isinstance(value, ReplayRow):
        return {key: _plain_copy(item) for key, item in value.items()}
    if isinstance(value, dict):
        return {key: _plain_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain_copy(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_plain_copy(item) for item in value)
    return value


class ReplayPage(list[ReplayRow]):
    """A generated page of replay rows.

    It behaves like the ``list[dict]`` returned by
    :meth:`mimesis.schema.Schema.create` while also carrying the identifiers
    used to generate it.
    """

    def __init__(
        self,
        rows: Sequence[ReplayRow],
        *,
        schema: ReplaySchema,
        row_ids: Sequence[Any],
        start: int,
        shard: int | None,
        shards: int | None,
    ) -> None:
        super().__init__(rows)
        self.schema = schema
        self.table_id = schema.table_id
        self.version = schema.version
        self.seed = schema.seed
        self.row_ids = list(row_ids)
        self.start = start
        self.shard = shard
        self.shards = shards

    @property
    def rows(self) -> ReplayPage:
        """Return the page itself as a list of rows."""
        return self

    def by_row_id(self, row_id: Any) -> ReplayRow:
        """Return a row by its stable row identifier."""
        try:
            index = self.row_ids.index(row_id)
        except ValueError as err:
            raise KeyError(row_id) from err
        return self[index]

    def column(self, field_id_or_name: str) -> list[Any]:
        """Return one column by field identity or display name."""
        values: list[Any] = []
        for row in self:
            if row.has_id(field_id_or_name):
                values.append(row.by_id(field_id_or_name))
            else:
                values.append(row[field_id_or_name])
        return values

    def to_dicts(self, *, by: str = "name") -> list[dict[str, Any]]:
        """Return plain dictionaries for the whole page."""
        return [row.to_dict(by=by) for row in self]


class ReplaySchema:
    """A deterministic, field-isolated replay schema.

    Example::

        table = ReplaySchema("positions", version="2026-11", seed=0xFF)
        table.field("id", "increment", name="id")
        table.field("quantity", "integer_number", name="quantity",
                    start=1, end=100)
        table.field("double_quantity", name="double_quantity",
                    derive=lambda ctx: ctx["quantity"] * 2,
                    depends_on=["quantity"])

        page = table.create(rows=3)
        resumed = table.resume(2, rows=1)

    The same ``table_id``, ``version``, ``seed``, row identity and field
    identity always produce the same value.
    """

    __slots__ = (
        "_fields",
        "locale",
        "seed",
        "table_id",
        "version",
    )

    def __init__(
        self,
        table_id: str,
        fields: Mapping[str, Any] | Sequence[ReplayField] | None = None,
        *,
        version: str | int = "1",
        seed: Seed = MissingSeed,
        locale: Locale = Locale.DEFAULT,
    ) -> None:
        """Initialize a replay schema.

        :param table_id: Stable table identifier supplied by the caller.
        :param fields: Optional initial field declarations. A mapping is
            interpreted as ``{field_id: ReplayField}``; a sequence must contain
            :class:`ReplayField` objects.
        :param version: Input version. Values are stable per version.
        :param seed: Replay seed. Not shared with other providers.
        :param locale: Locale used by provider-backed fields.
        """
        if not isinstance(table_id, str) or not table_id:
            raise ReplayDeclarationError("table_id must be a non-empty string")

        self.table_id = table_id
        self.version = version
        self.seed = seed
        self.locale = locale
        self._fields: dict[str, ReplayField] = {}

        if fields is not None:
            items = fields.items() if isinstance(fields, Mapping) else fields
            for item in items:
                if isinstance(fields, Mapping):
                    field_id, declaration = item  # type: ignore[misc]
                    if isinstance(declaration, ReplayField):
                        self.add_field(declaration)
                    else:
                        raise ReplayDeclarationError(
                            f"Field «{field_id}» must be a ReplayField"
                        )
                else:
                    self.add_field(item)

    @property
    def fields(self) -> tuple[ReplayField, ...]:
        """Return declared fields in declaration order."""
        return tuple(self._fields.values())

    @property
    def field_ids(self) -> tuple[str, ...]:
        """Return field identities in declaration order."""
        return tuple(self._fields)

    def get_field(self, field_id: str) -> ReplayField:
        """Return a declared field by identity."""
        try:
            return self._fields[field_id]
        except KeyError as err:
            raise ReplayFieldError(
                field_id, f"Unknown replay field «{field_id}»"
            ) from err

    @property
    def input_version(self) -> str | int:
        """Alias for the input version."""
        return self.version

    def field(
        self,
        field_id: str,
        provider: Provider | Callable[[str], ReplayField] | None = None,
        name: str | None = None,
        *,
        key: Callable[..., Any] | None = None,
        depends_on: Sequence[str | ReplayField] = (),
        derive: Derive | None = None,
        path: str | None = None,
        value: Any = _UNSET,
        nested: ReplaySchema | None = None,
        count: int | None = None,
        version: str | int | None = None,
        **kwargs: Any,
    ) -> ReplayField:
        """Declare and register a field.

        ``provider`` may also be a factory returned by :func:`provided`,
        :func:`derive`, :func:`display`, or :func:`nested`.

        :param field_id: Stable field identity.
        :param provider: Provider method name, callable, or field factory.
        :param name: Display column name.
        :param key: Optional key function for provider results.
        :param depends_on: Fields used by ``derive``.
        :param derive: Callable receiving a :class:`ReplayContext`.
        :param path: Dotted output path, e.g. ``"warehouse.name"``.
        :param value: Constant value.
        :param nested: Nested replay schema.
        :param count: Nested row count.
        :param version: Optional field-level input version.
        :param kwargs: Provider method arguments.
        :return: The registered :class:`ReplayField`.
        """
        if isinstance(provider, _FieldFactory):
            return self.add_field(
                _merge_factory(
                    provider,
                    field_id,
                    name=name,
                    key=key,
                    path=path,
                    count=count,
                    version=version,
                    kw=kwargs,
                )
            )

        declaration = ReplayField(
            field_id=field_id,
            provider=provider,  # type: ignore[arg-type]
            name=name,
            key=key,
            depends_on=depends_on,
            derive=derive,
            path=path,
            value=value,
            nested=nested,
            count=count,
            version=version,
            **kwargs,
        )
        return self.add_field(declaration)

    def add_field(self, field: ReplayField, /, **kwargs: Any) -> ReplayField:
        """Register an existing :class:`ReplayField`.

        For convenience a string field identity may be passed together with
        the same keyword arguments accepted by :meth:`field`.

        :param field: Field declaration or field identity.
        :param kwargs: Declaration arguments when ``field`` is a string.
        :return: The registered field.
        """
        if isinstance(field, str):
            return self.field(field, **kwargs)
        if not isinstance(field, ReplayField):
            raise ReplayDeclarationError("Expected a ReplayField declaration")
        if field.field_id in self._fields:
            raise ReplayDeclarationError(
                f"Field «{field.field_id}» is already declared"
            )
        self._fields[field.field_id] = field
        return field

    define = field
    declare = field

    def remove_field(self, field_id_or_field: str | ReplayField) -> None:
        """Remove a field declaration."""
        field_id = (
            field_id_or_field.field_id
            if isinstance(field_id_or_field, ReplayField)
            else field_id_or_field
        )
        if field_id not in self._fields:
            raise ReplayFieldError(field_id, f"Unknown replay field «{field_id}»")
        del self._fields[field_id]

    def replace_field_id(self, old: str, new: str) -> None:
        """Change a field identity.

        The display name is preserved: when it previously defaulted to the
        old identity, it is pinned to that value so existing display columns
        and ``depends_on`` references keep pointing at this field.  String
        references in ``depends_on`` are updated as well.
        """
        if old not in self._fields:
            raise ReplayFieldError(old, f"Unknown replay field «{old}»")
        if new in self._fields and new != old:
            raise ReplayDeclarationError(f"Field «{new}» is already declared")

        field = self._fields.pop(old)
        if field.name is None and field.path is None:
            field.name = old
        field.field_id = new
        self._fields[new] = field

        for other in self._fields.values():
            other.dependencies = tuple(
                new if dependency == old else dependency
                for dependency in other.dependencies
            )

    def update_dependencies(
        self,
        field_id: str,
        depends_on: Sequence[str | ReplayField],
    ) -> ReplayField:
        """Replace a field's declared dependencies.

        Only the effect chain rooted at this field can change as a result.
        Unrelated fields keep their derived values.
        """
        field = self.get_field(field_id)
        field.dependencies = tuple(depends_on)
        return field

    def display_name_index(self) -> dict[str, tuple[str, ...]]:
        """Return display name to field identities."""
        index: dict[str, list[str]] = {}
        for field in self._fields.values():
            index.setdefault(field.display_name, []).append(field.field_id)
        return {name: tuple(ids) for name, ids in index.items()}

    def _describe_dependencies(self) -> dict[str, tuple[str, ...]]:
        """Resolve declared dependencies to field identities.

        Resolution accepts, in order: a :class:`ReplayField` object, a field
        identity, a unique display name, or a unique output path.  This keeps
        declarations stable when an identity is renamed with
        :meth:`replace_field_id`, as long as the display name still points at
        the same field.
        """
        by_alias: dict[str, list[str]] = {}
        for field in self._fields.values():
            for alias in {field.field_id, field.display_name, field.display_path}:
                by_alias.setdefault(alias, [])
                if field.field_id not in by_alias[alias]:
                    by_alias[alias].append(field.field_id)

        return {
            field.field_id: self._resolve_field_dependencies(field, by_alias)
            for field in self._fields.values()
        }

    def _resolve_field_dependencies(
        self,
        field: ReplayField,
        by_alias: Mapping[str, Sequence[str]],
    ) -> tuple[str, ...]:
        """Resolve one field's declared dependencies."""
        targets: list[str] = []
        for dependency in field.dependencies:
            target = self._resolve_dependency(field, dependency, by_alias)
            if target == field.field_id:
                raise ReplayCycleError([field.field_id, field.field_id])
            if target not in targets:
                targets.append(target)
        return tuple(targets)

    def _resolve_dependency(
        self,
        field: ReplayField,
        dependency: str | ReplayField,
        by_alias: Mapping[str, Sequence[str]],
    ) -> str:
        """Resolve a single dependency token to a field identity."""
        if isinstance(dependency, ReplayField):
            if dependency.field_id not in self._fields:
                raise ReplayFieldError(
                    dependency.field_id,
                    f"Unknown replay field «{dependency.field_id}» in "
                    f"dependencies of «{field.field_id}»",
                )
            return dependency.field_id

        candidates = by_alias.get(dependency, ())
        if not candidates:
            raise ReplayFieldError(
                dependency,
                f"Unknown replay field «{dependency}» in "
                f"dependencies of «{field.field_id}»",
            )
        if len(candidates) > 1:
            raise ReplayFieldError(
                dependency,
                f"Display name «{dependency}» does not identify exactly one field",
            )
        return candidates[0]

    def _resolve_dependencies(self) -> dict[str, tuple[str, ...]]:
        """Resolve the complete dependency graph."""
        return self._describe_dependencies()

    def validate(self) -> None:
        """Validate the declaration graph.

        This is called automatically before generation.  It raises
        :class:`~mimesis.exceptions.ReplayCycleError` for circular field
        dependencies and :class:`~mimesis.exceptions.ReplayFieldError` for
        unknown dependencies.

        No values are produced during validation.
        """
        self._validate_nested_graphs(set())

    def _validate_nested_graphs(self, visiting: set[int]) -> None:
        """Validate this schema and its nested schemas.

        Each nested schema is validated with its own field identities, and
        the ``visiting`` set stops self-embedding declarations from recursing
        forever.
        """
        marker = id(self)
        if marker in visiting:
            raise ReplayCycleError([self.table_id, self.table_id])

        visiting.add(marker)
        try:
            resolved = self._resolve_dependencies()
            self._topological_order(resolved)
            for field in self._fields.values():
                nested_schema = field.nested
                if nested_schema is not None:
                    nested_schema._validate_nested_graphs(  # noqa: SLF001
                        visiting
                    )
        finally:
            visiting.discard(marker)

    def _topological_order(
        self,
        resolved: Mapping[str, Sequence[str]] | None = None,
    ) -> list[ReplayField]:
        """Return fields ordered so that dependencies come first."""
        dependencies = (
            self._resolve_dependencies() if resolved is None else resolved
        )
        ordered: list[ReplayField] = []
        visited: set[str] = set()
        visiting: list[str] = []

        def visit(field_id: str) -> None:
            if field_id in visited:
                return
            if field_id in visiting:
                start = visiting.index(field_id)
                cycle = [*visiting[start:], field_id]
                raise ReplayCycleError(cycle)

            visiting.append(field_id)
            for dependency in dependencies[field_id]:
                visit(dependency)
            visiting.pop()
            visited.add(field_id)
            ordered.append(self._fields[field_id])

        for field_id in self._fields:
            visit(field_id)

        return ordered

    def _seed_for(
        self,
        *,
        field: ReplayField,
        row_id: Any,
        salt: int | None = None,
    ) -> int:
        version = self.version if field.version is None else field.version
        parts = {
            "table_id": self.table_id,
            "version": version,
            "seed": self.seed,
            "row_id": row_id,
            "field_id": field.field_id,
            "locale": self.locale.value,
        }
        if salt is not None:
            parts["salt"] = salt
        return _derive_subseed(**parts)

    def _compute_field(
        self,
        *,
        field: ReplayField,
        row_id: Any,
        index: int,
        values: Mapping[str, Any],
        dependencies: Mapping[str, Any],
        salt: int | None = None,
    ) -> Any:
        if field.nested is not None:
            return self._compute_nested(
                field=field,
                row_id=row_id,
                salt=salt,
            )

        if field.derive is not None:
            seed = self._seed_for(
                field=field,
                row_id=row_id,
                salt=salt,
            )
            context = ReplayContext(
                schema=self,
                field=field,
                row_id=row_id,
                index=index,
                values=values,
                dependencies=dependencies,
                random=Random(seed),
            )
            return _call_with_context(field.derive, context)

        if field.provider is not None:
            seed = self._seed_for(
                field=field,
                row_id=row_id,
                salt=salt,
            )
            provider = field.provider
            if callable(provider):
                field_generator = Field(self.locale, seed=seed)
                return _call_provider(provider, field_generator)
            if provider in {"increment", "numeric.increment"}:
                return self._deterministic_increment(
                    field=field,
                    row_id=row_id,
                    seed=seed,
                )
            field_generator = Field(self.locale, seed=seed)
            return field_generator(provider, key=field.key, **field.kwargs)

        if field.value is not _UNSET:
            return field.value

        raise ReplayDeclarationError(
            f"Field «{field.field_id}» does not declare a value source"
        )

    @staticmethod
    def _deterministic_increment(
        *,
        field: ReplayField,
        row_id: Any,
        seed: int,
    ) -> int:
        """Return a deterministic counter value for a row identity.

        ``increment`` is stateful in the regular provider API, so replay
        cannot call it directly without making values depend on evaluation
        order.  Integer row identities map to contiguous integers starting at
        ``start``; other identities map to a stable integer derived from the
        row identifier.
        """
        start = int(field.kwargs.get("start", 1))
        step = int(field.kwargs.get("step", 1))
        if isinstance(row_id, int) and not isinstance(row_id, bool):
            return start + row_id * step
        return start + (seed % (2**31)) * step

    def _compute_nested(
        self,
        *,
        field: ReplayField,
        row_id: Any,
        salt: int | None = None,
    ) -> Any:
        nested = field.nested
        if nested is None:  # pragma: no cover - guarded by caller
            return None

        nested_salt = self._seed_for(
            field=field,
            row_id=row_id,
            salt=salt,
        )
        nested.validate()

        if field.count is None:
            nested_page = nested.generate_page(row_ids=[0], salt=nested_salt)
            return nested_page[0]

        if field.count < 0:
            raise ReplayDeclarationError(
                f"Nested count for «{field.field_id}» must be >= 0"
            )
        nested_page = nested.generate_page(
            row_ids=list(range(field.count)),
            salt=nested_salt,
        )
        return list(nested_page)

    def generate_page(
        self,
        *,
        row_ids: Sequence[Any],
        start: int = 0,
        shard: int | None = None,
        shards: int | None = None,
        salt: int | None = None,
    ) -> ReplayPage:
        """Generate a page for explicit row identities.

        This is the internal entry point for nested schemas.  ``salt`` is a
        stable parent-derived integer that keeps nested schemas independent
        from top-level generation with the same table identity.
        """
        self.validate()
        return self._create_page(
            row_ids=row_ids,
            start=start,
            shard=shard,
            shards=shards,
            salt=salt,
        )

    def _create_page(
        self,
        *,
        row_ids: Sequence[Any],
        start: int,
        shard: int | None,
        shards: int | None,
        salt: int | None = None,
    ) -> ReplayPage:
        """Generate a page for already-resolved row identities.

        Generation is all-or-nothing: the page is returned only after every
        value has been computed, so a failing field never exposes a partial
        sample to the caller.
        """
        resolved = self._resolve_dependencies()
        ordered = self._topological_order(resolved)

        seen: set[Any] = set()
        for row_id in row_ids:
            if row_id in seen:
                raise ReplayDeclarationError(
                    f"Duplicate row identifier «{row_id}»"
                )
            seen.add(row_id)

        rows: list[ReplayRow] = []
        for index, row_id in enumerate(row_ids):
            values = self._compute_row(
                row_id=row_id,
                index=index,
                ordered=ordered,
                resolved=resolved,
                salt=salt,
            )
            rows.append(_build_row(schema=self, values=values))

        return ReplayPage(
            rows,
            schema=self,
            row_ids=row_ids,
            start=start,
            shard=shard,
            shards=shards,
        )

    def _compute_row(
        self,
        *,
        row_id: Any,
        index: int,
        ordered: Sequence[ReplayField],
        resolved: Mapping[str, Sequence[str]],
        salt: int | None,
    ) -> dict[str, Any]:
        """Compute all field values for one row."""
        values: dict[str, Any] = {}
        for field in ordered:
            dependencies = {
                dependency: values[dependency]
                for dependency in resolved[field.field_id]
            }
            values[field.field_id] = self._compute_field(
                field=field,
                row_id=row_id,
                index=index,
                values=values,
                dependencies=dependencies,
                salt=salt,
            )
        return values

    def _resolve_row_ids(
        self,
        *,
        rows: int | Sequence[Any] | None,
        start: int,
        count: int | None,
        row_ids: Sequence[Any] | None,
        page: int | None,
        page_size: int | None,
        resume_from: int | None,
    ) -> tuple[list[Any], int]:
        start, count = self._resolve_window(
            start=start,
            count=count,
            page=page,
            page_size=page_size,
            resume_from=resume_from,
        )
        return self._resolve_candidates(
            rows=rows,
            start=start,
            count=count,
            row_ids=row_ids,
        ), start

    @staticmethod
    def _resolve_window(
        *,
        start: int,
        count: int | None,
        page: int | None,
        page_size: int | None,
        resume_from: int | None,
    ) -> tuple[int, int | None]:
        """Apply resume/page options to the default row window."""
        if resume_from is not None:
            if start != 0:
                raise ReplayDeclarationError(
                    "Specify either start or resume_from, not both"
                )
            start = resume_from

        if page is not None:
            if page_size is None:
                raise ReplayDeclarationError(
                    "page_size is required when page is specified"
                )
            start = page * page_size
            count = page_size

        return start, count

    @staticmethod
    def _resolve_candidates(
        *,
        rows: int | Sequence[Any] | None,
        start: int,
        count: int | None,
        row_ids: Sequence[Any] | None,
    ) -> list[Any]:
        """Resolve the row identities to generate."""
        if row_ids is not None:
            if rows is not None or count is not None:
                raise ReplayDeclarationError(
                    "row_ids cannot be combined with rows or count"
                )
            return list(row_ids)

        if isinstance(rows, Sequence):
            if count is not None:
                raise ReplayDeclarationError(
                    "rows-as-sequence cannot be combined with count"
                )
            return list(rows)

        if count is None:
            count = 10 if rows is None else rows
        if count < 0:
            raise ReplayDeclarationError("count must be >= 0")
        return list(range(start, start + count))

    @staticmethod
    def _apply_shard(
        row_ids: Sequence[Any],
        *,
        shard: int | None,
        shards: int | None,
    ) -> list[Any]:
        """Partition row identities across shards.

        Integer identities are partitioned by ``row_id % shards`` so each
        shard covers a disjoint slice of the global row sequence.  Other
        identities fall back to their position in the resolved sequence.
        """
        if shard is None and shards is None:
            return list(row_ids)
        if shards is None or shards < 1:
            raise ReplayDeclarationError("shards must be >= 1")
        if shard is None or not 0 <= shard < shards:
            raise ReplayDeclarationError(
                "shard must satisfy 0 <= shard < shards"
            )

        selected: list[Any] = []
        for index, row_id in enumerate(row_ids):
            if isinstance(row_id, int) and not isinstance(row_id, bool):
                belongs = row_id % shards == shard
            else:
                belongs = index % shards == shard
            if belongs:
                selected.append(row_id)
        return selected

    def create(
        self,
        rows: int | Sequence[Any] | None = None,
        *,
        start: int = 0,
        count: int | None = None,
        row_ids: Sequence[Any] | None = None,
        shard: int | None = None,
        shards: int | None = None,
        page: int | None = None,
        page_size: int | None = None,
        resume_from: int | None = None,
    ) -> ReplayPage:
        """Generate a replay page.

        Row identities are explicit: either pass ``row_ids`` or let them be
        the integers in ``[start, start + count)``.  Values are keyed by row
        identity, so generating a shard or resuming from a later row never
        changes previously generated values.

        :param rows: Row count, or an explicit sequence of row identities.
        :param start: First default row identity.
        :param count: Number of default row identities.
        :param row_ids: Explicit stable row identities.
        :param shard: Zero-based shard index.
        :param shards: Total number of shards.
        :param page: Zero-based page index (requires ``page_size``).
        :param page_size: Rows per page.
        :param resume_from: Alias for ``start`` when reopening locally.
        :return: Generated page.
        """
        candidates, effective_start = self._resolve_row_ids(
            rows=rows,
            start=start,
            count=count,
            row_ids=row_ids,
            page=page,
            page_size=page_size,
            resume_from=resume_from,
        )
        candidates = self._apply_shard(candidates, shard=shard, shards=shards)

        self.validate()
        return self._create_page(
            row_ids=candidates,
            start=effective_start,
            shard=shard,
            shards=shards,
        )

    generate = create
    page = create

    def resume(
        self,
        row: int | Any,
        *,
        rows: int | Sequence[Any] | None = None,
        count: int | None = None,
        row_ids: Sequence[Any] | None = None,
        shard: int | None = None,
        shards: int | None = None,
    ) -> ReplayPage:
        """Reopen generation starting at a row.

        :param row: First row identity to generate (normally an integer).
        :param rows: Row count or explicit identities.
        :param count: Number of rows.
        :param row_ids: Explicit identities (``row`` is then ignored).
        :param shard: Zero-based shard index.
        :param shards: Total number of shards.
        :return: Generated page.
        """
        if row_ids is not None:
            return self.create(
                row_ids=row_ids,
                shard=shard,
                shards=shards,
                resume_from=None,
            )
        return self.create(
            rows=rows,
            count=count,
            start=row,
            shard=shard,
            shards=shards,
        )

    def reseed(self, seed: Seed = MissingSeed) -> None:
        """Change the replay seed.

        This only affects this replay schema; no global or shared provider
        random generator is touched.
        """
        self.seed = seed

    def __repr__(self) -> str:
        return (
            f"ReplaySchema({self.table_id!r}, version={self.version!r}, "
            f"fields={list(self._fields)!r})"
        )


def _provider_wants_random(provider: Callable[..., Any]) -> bool:
    """Return whether a callable provider accepts a random argument."""
    try:
        signature = inspect.signature(provider)
    except (TypeError, ValueError):  # pragma: no cover - builtins vary
        return False
    positional = [
        parameter
        for parameter in signature.parameters.values()
        if parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    return len(positional) >= 2


def _call_provider(provider: Callable[..., Any], field: Field) -> Any:
    """Call a custom provider with the arity it declares."""
    if _provider_wants_random(provider):
        return provider(field, field.get_random_instance())
    return provider(field)


def _build_row(
    *,
    schema: ReplaySchema,
    values: Mapping[str, Any],
) -> ReplayRow:
    """Build a row from per-identity values."""
    row = ReplayRow({}, _values=values)
    owners: dict[str, str] = {}

    for field in schema.fields:
        path = field.display_path
        _assign_path(
            row,
            owners=owners,
            path=path,
            field_id=field.field_id,
            value=values[field.field_id],
        )

    return row


def _assign_path(
    row: ReplayRow,
    *,
    owners: dict[str, str],
    path: str,
    field_id: str,
    value: Any,
) -> None:
    """Assign a value into a (possibly nested) display path."""
    parts = path.split(".") if path else [field_id]
    container: dict[str, Any] = row
    prefix: list[str] = []

    for part in parts[:-1]:
        prefix.append(part)
        current_path = ".".join(prefix)
        existing = container.get(part)
        if existing is None:
            child: dict[str, Any] = {}
            container[part] = child
            container = child
        elif isinstance(existing, dict) and not isinstance(
            existing, ReplayColumnGroup
        ):
            container = existing
        else:
            raise ReplayDeclarationError(
                f"Display path «{current_path}» is used as both a value "
                f"and a nested path"
            )

    leaf = parts[-1]
    owner = owners.get(path)
    if owner is None:
        container[leaf] = value
        owners[path] = field_id
        return

    existing = container.get(leaf)
    if isinstance(existing, ReplayColumnGroup):
        existing.add(field_id, value)
    else:
        group = ReplayColumnGroup({owner: existing})
        group.add(field_id, value)
        container[leaf] = group


Replay = ReplaySchema
ReplayTable = ReplaySchema
SchemaReplay = ReplaySchema
