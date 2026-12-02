from __future__ import annotations

import copy

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any

from tomlkit.container import Container
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.exceptions import ExtractionError
from tomlkit.exceptions import ForbiddenReference
from tomlkit.exceptions import NonExistentKey
from tomlkit.items import AoT
from tomlkit.items import Comment
from tomlkit.items import Table
from tomlkit.items import Trivia
from tomlkit.items import Whitespace
from tomlkit.toml_document import TOMLDocument


def _segments(path: str | Sequence[str]) -> tuple[str, ...]:
    """Split a dotted reference into its key segments."""
    if isinstance(path, str):
        parts: tuple[str, ...] = tuple(path.split("."))
    else:
        parts = tuple(path)
    if not parts or any(not part for part in parts):
        raise ExtractionError(f"Invalid reference path: {path!r}")
    return parts


def _path_name(path: Iterable[str]) -> str:
    return ".".join(path)


def _resolve(document: TOMLDocument, path: tuple[str, ...]) -> Table:
    """Resolve an absolute dotted path to the table it names.

    A table split out of order resolves to an ``OutOfOrderTableProxy``; its
    merged contents are rebuilt into a single concrete table so the copy
    carries every fragment once and re-reads as the same table.
    """
    current: Any = document
    for segment in path:
        try:
            current = current[segment]
        except NonExistentKey:
            raise ExtractionError(
                f"Referenced configuration {_path_name(path)} does not exist"
            ) from None
    if isinstance(current, Table):
        return current
    if isinstance(current, OutOfOrderTableProxy):
        rebuilt = Table(Container(True), Trivia(), False, is_super_table=True)
        for key, child in current.items():
            rebuilt.append(key, copy.deepcopy(child))
        rebuilt.append(None, Whitespace("\n"))
        return rebuilt
    if isinstance(current, Container) and not current.value:
        return Table(current, Trivia(), False, is_super_table=True)
    raise ExtractionError(f"Referenced configuration {_path_name(path)} is not a table")


def _permit_predicate(
    permit: Iterable[str] | Mapping[object, Iterable[str]],
) -> Any:
    """Return a ``(source) -> set of allowed paths`` lookup."""
    if isinstance(permit, Mapping):
        per_source = {
            source: {_path_name(_segments(path)) for path in paths}
            for source, paths in permit.items()
        }

        def allowed_for(source: object) -> set[str]:
            return per_source.get(source, set())

        return allowed_for

    global_allowed = {_path_name(_segments(path)) for path in permit}
    return lambda source: global_allowed


def _select_elements(
    document: TOMLDocument,
    tables: Mapping[str, Iterable[object]],
    identifier: str,
) -> list[tuple[str, Table]]:
    selected: list[tuple[str, Table]] = []
    for name, wanted in tables.items():
        if name not in document:
            raise ExtractionError(f"Source table {name!r} does not exist")
        aot = document[name]
        if not isinstance(aot, AoT):
            raise ExtractionError(f"{name!r} is not an array of tables")
        wanted_ids = list(wanted)
        found: dict[object, Table] = {}
        for element in aot:
            if identifier not in element:
                continue
            value = element[identifier]
            unwrapped = value.unwrap() if hasattr(value, "unwrap") else value
            if unwrapped in wanted_ids:
                found[unwrapped] = element
        for wanted_id in wanted_ids:
            if wanted_id not in found:
                raise ExtractionError(
                    f"Source {wanted_id!r} does not exist in {name!r}"
                )
            selected.append((name, found[wanted_id]))
    return selected


def _strip_trailing_attachment(table: Table) -> None:
    """Drop comment/whitespace lines that trail ``table`` but belong elsewhere.

    The parser attaches a comment that follows a table to the *preceding*
    table's body, so the last selected element can carry comments that
    introduced unrelated content in the master. Walk the outermost tail chain
    and remove those lines; comments sitting between the element's own keys
    are untouched.
    """
    body = table.value.body
    while body:
        key, value = body[-1]
        if key is None and isinstance(value, (Comment, Whitespace)):
            body.pop()
            continue
        if isinstance(value, Table):
            _strip_trailing_attachment(value)
        break


def _copy_element(element: Table) -> Table:
    """Copy one array-of-tables element, keeping its own subtables attached.

    A shallow copy would share nested tables with the master document, and
    re-attaching a subtable copied from a different element would attach the
    wrong instance's content. A deep copy keeps every subtable owned by the
    element it was taken from. Trailing lines the parser parked in the
    element's last table are dropped so unrelated content does not follow it.
    """
    copied = copy.deepcopy(element)
    _strip_trailing_attachment(copied)
    return copied


def _append_reference(
    document: TOMLDocument,
    output: TOMLDocument,
    path: tuple[str, ...],
    root_tables: dict[str, Table],
) -> None:
    """Attach one referenced configuration to ``output`` exactly once."""
    value = _resolve(document, path)

    if len(path) == 1:
        if path[0] in output:
            raise ExtractionError(
                f"Reference {_path_name(path)} collides with an existing table"
            )
        output.append(path[0], copy.deepcopy(value))
        return

    parent: Table
    for index, segment in enumerate(path[:-1]):
        if index == 0:
            root = root_tables.get(segment)
            if root is None:
                root = Table(Container(True), Trivia(), False, is_super_table=True)
                if segment in output:
                    raise ExtractionError(
                        f"Reference {_path_name(path)} collides with an existing table"
                    )
                output.append(segment, root)
                root_tables[segment] = root
            parent = root
            continue

        child = parent.get(segment)
        if child is None:
            child = Table(Container(True), Trivia(), False, is_super_table=True)
            parent.append(segment, child)
        if not isinstance(child, Table):
            raise ExtractionError(
                f"Reference {_path_name(path)} crosses a non-table value"
            )
        parent = child

    if path[-1] in parent:
        raise ExtractionError(f"Reference {_path_name(path)} is defined more than once")
    parent.append(path[-1], copy.deepcopy(value))


def extract(
    document: TOMLDocument,
    select: Mapping[str, Iterable[object]],
    *,
    references: Mapping[object, Iterable[str | Sequence[str]]] | None = None,
    permit: Iterable[str] | Mapping[object, Iterable[str]] = (),
    identifier: str = "id",
) -> TOMLDocument:
    """Build a self-contained handoff document from a subset of ``document``.

    ``select`` maps a top-level array-of-tables name to the identifiers of the
    elements to carry over. Each selected element is copied in full, so the
    same-named subtables (for example ``[sources.decode]``) stay attached to
    the element they belong to rather than to another instance.

    ``references`` maps each selected identifier to the configuration tables
    it actually uses, given as absolute dotted paths (for example
    ``"decoders.csv-standard"``). Only those configurations are copied, and a
    configuration shared by several sources is emitted once while every
    source keeps its real reference.

    ``permit`` lists the configurations that may accompany the selected
    sources, either globally or per source. A reference outside that set aborts
    the extraction with :class:`~tomlkit.exceptions.ForbiddenReference` and
    leaves the original document untouched: a configuration that is forbidden
    for one source cannot be published on its own.

    The returned document is independent of the original: re-reading it
    yields the same sources with the same ownership and references.
    """
    references = references or {}
    allowed_for = _permit_predicate(permit)

    selected = _select_elements(document, select, identifier)
    selected_ids = [element[identifier].unwrap() for _name, element in selected]

    included: dict[str, tuple[str, ...]] = {}
    for source in selected_ids:
        for reference in references.get(source, ()):
            path = _segments(reference)
            name = _path_name(path)
            if name not in allowed_for(source):
                raise ForbiddenReference(source, name)
            included.setdefault(name, path)

    output = TOMLDocument()
    for name, element in selected:
        if name not in output:
            output.append(name, AoT([], name=name, parsed=True))
        aot = output[name]
        aot.append(_copy_element(element))
        if len(aot) > 1:
            previous = aot[-2].value.body
            if previous and not isinstance(previous[-1][1], (Comment, Whitespace)):
                aot[-2].append(None, Whitespace("\n"))

    root_tables: dict[str, Table] = {}
    for name in sorted(included):
        _append_reference(document, output, included[name], root_tables)

    return output
