"""Shared helpers for version-scoped Define-XML inventories.

A *Define-XML inventory* is the set of tabular Dataset-JSON datasets that
:class:`~odmlib.dataset_json_1_1.define_flattener.DefineFlattener` produces
from one metadata version.  A project may keep several metadata versions at
once, and those versions must stay separate:

* the same OID can be reused with a different type in a later version;
* a ``WhereClauseDef`` OID can mean different conditions in each version;
* the same ``ItemDef`` can be shared by two datasets while each dataset's
  ``ItemRef`` carries its own ``WhereClauseRef`` qualification.

Merging the tables first and splitting them again loses all three facts, so
the multi-version API keeps one inventory per metadata version and rebuilds
each version from its own tables.

This module holds the small value types and row readers shared by the
flattener and the builder.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Mapping, Optional


#: Extension table holding every ``ItemRef`` -> ``WhereClauseRef`` edge.
#: Emitted by the multi-version flattener; optional when reading, so the
#: single-version tables keep working unchanged.
ITEM_REF_WHERE_CLAUSE_TABLE = "item_ref_where_clauses"


@dataclass(frozen=True)
class WhereClauseReferenceIssue:
    """A ``WhereClauseRef`` that does not resolve within its own version.

    The issue is reported at the location that *contains* the reference, not
    at a definition.  A missing target has no definition location, and a
    definition with the same OID in another metadata version is not a
    substitute.

    Attributes:
        scope: Metadata-version label (normally the ``MetaDataVersion`` OID,
            or the caller-supplied label of a multi-version inventory).
            ``None`` when a single unlabelled inventory is scanned.
        table: Inventory table holding the reference: ``"value_level"`` for
            the single-column fallback, or ``"item_ref_where_clauses"`` for
            the per-``ItemRef`` extension table.
        parent_type: ``"ItemGroupDef"`` or ``"ValueListDef"``.
        owner_oid: OID of the referencing owner: ``DatasetOID`` for a dataset
            ``ItemRef``, ``ValueListOID`` for a value-list ``ItemRef``.
        item_oid: ``ItemOID`` of the referencing ``ItemRef``.
        where_clause_oid: The unresolved ``WhereClauseOID`` value.
    """

    scope: Optional[str]
    table: str
    parent_type: str
    owner_oid: str
    item_oid: str
    where_clause_oid: str

    @property
    def metadata_version(self) -> Optional[str]:
        """Alias for :attr:`scope` using the Define-XML term."""
        return self.scope

    @property
    def location(self) -> str:
        """Compact, human-readable path to the referencing row."""
        return (f"{self.parent_type}[{self.owner_oid}]"
                f"/ItemRef[{self.item_oid}]/WhereClauseRef[{self.where_clause_oid}]")

    def __str__(self) -> str:
        where = f"metadata version {self.scope!r}" if self.scope else "single version"
        return (
            f"{where}: {self.location} references undefined "
            f"WhereClauseDef {self.where_clause_oid}"
        )


# Descriptive alias for callers that prefer an "unresolved reference" name.
UnresolvedWhereClauseRef = WhereClauseReferenceIssue


class VersionedBuildResult(dict):
    """Result of rebuilding more than one metadata version.

    Behaves exactly like ``dict[str, ODM]`` so ``result["v1"]`` returns the
    rebuilt root, while ``result.issues["v1"]`` (or :meth:`issues_for`)
    returns the reference diagnostics collected while building that version.

    Attributes:
        issues: Mapping of metadata-version label to a list of
            :class:`WhereClauseReferenceIssue`, in reference order.
    """

    def __init__(self, odms: Optional[Mapping[str, Any]] = None,
                 issues: Optional[Mapping[str, list[WhereClauseReferenceIssue]]] = None):
        super().__init__(odms or {})
        self.issues = {label: list(items) for label, items in (issues or {}).items()}

    def issues_for(self, scope: str) -> list[WhereClauseReferenceIssue]:
        """Return the diagnostics collected for *scope* (empty if none)."""
        return list(self.issues.get(scope, []))


def _rows(datasets: Mapping[str, Any], name: str) -> list[dict]:
    """Return a dataset's rows as dicts keyed by column name.

    An absent dataset yields an empty list, so extension tables stay
    optional for callers that only have the single-version tables.
    """
    ds = datasets.get(name) if isinstance(datasets, Mapping) else None
    if ds is None:
        return []
    col_names = [c.name for c in ds.columns]
    return [dict(zip(col_names, row)) for row in (getattr(ds, "rows", None) or [])]


def _defined_where_clause_oids(datasets: Mapping[str, Any]) -> set[str]:
    """Return every ``WhereClauseDef`` OID defined in one inventory."""
    return {
        row["WhereClauseOID"]
        for row in _rows(datasets, "where_clauses")
        if row.get("WhereClauseOID")
    }


def iter_where_clause_refs(
    datasets: Mapping[str, Any],
) -> Iterator[tuple[str, str, str, str, int, str]]:
    """Yield the effective references the builder will materialize.

    Yields ``(table, parent_type, owner_oid, item_oid, order, where_clause_oid)``.
    Extension rows win; the ``value_level`` single-column fallback is only
    used for a ``(ValueListOID, ItemOID)`` pair that the extension table does
    not cover, so nothing is emitted twice.
    """
    extension_rows = _rows(datasets, ITEM_REF_WHERE_CLAUSE_TABLE)
    covered: set[tuple[str, str, str]] = set()
    for row in extension_rows:
        parent_type = row["ParentType"]
        owner_oid = row["ParentOID"]
        item_oid = row["ItemOID"]
        covered.add((parent_type, owner_oid, item_oid))
        order = row.get("WhereClauseRefOrder")
        yield (
            ITEM_REF_WHERE_CLAUSE_TABLE,
            parent_type,
            owner_oid,
            item_oid,
            1 if order is None else int(order),
            row["WhereClauseOID"],
        )

    for row in _rows(datasets, "value_level"):
        wc_oid = row.get("WhereClauseOID")
        if not wc_oid:
            continue
        owner_oid = row["ValueListOID"]
        item_oid = row["ItemOID"]
        if ("ValueListDef", owner_oid, item_oid) in covered:
            continue
        yield ("value_level", "ValueListDef", owner_oid, item_oid, 1, wc_oid)


def find_unresolved_where_clause_refs(
    datasets: Mapping[str, Any],
    scope: Optional[str] = None,
) -> list[WhereClauseReferenceIssue]:
    """Report references whose target is absent from *this* inventory.

    Only the referencing location is reported.  The function never looks in
    another metadata version for a definition and never synthesizes one.

    Args:
        datasets: One version's inventory tables.
        scope: Metadata-version label recorded on each issue.

    Returns:
        list[WhereClauseReferenceIssue]: One issue per distinct referencing
        location and target, in table/reference order.
    """
    defined = _defined_where_clause_oids(datasets)
    issues: list[WhereClauseReferenceIssue] = []
    seen: set[tuple[str, str, str, str]] = set()
    for table, parent_type, owner_oid, item_oid, _order, wc_oid in \
            iter_where_clause_refs(datasets):
        if wc_oid in defined:
            continue
        key = (parent_type, owner_oid, item_oid, wc_oid)
        if key in seen:
            continue
        seen.add(key)
        issues.append(WhereClauseReferenceIssue(
            scope=scope,
            table=table,
            parent_type=parent_type,
            owner_oid=owner_oid,
            item_oid=item_oid,
            where_clause_oid=wc_oid,
        ))
    return issues


def normalize_version_sources(versions: Any) -> list[tuple[Optional[str], Any]]:
    """Normalize accepted multi-version inputs to ``(label, source)`` pairs.

    Accepted forms:

    * mapping ``{label: odm_root}``
    * iterable of ``(label, odm_root)`` pairs
    * iterable of ``odm_root`` objects, labelled later from their
      ``MetaDataVersion.OID``

    Args:
        versions: One of the forms above.

    Returns:
        list: Ordered ``(label, source)`` pairs.  ``label`` is ``None`` when
        the caller did not supply one.

    Raises:
        TypeError: If *versions* is not a mapping or iterable.
        ValueError: If an explicit label is empty.
    """
    if isinstance(versions, Mapping):
        pairs = list(versions.items())
    else:
        try:
            items = list(versions)
        except TypeError as exc:
            raise TypeError(
                "versions must be a mapping of label -> ODM root, a sequence "
                "of (label, ODM root) pairs, or a sequence of ODM roots"
            ) from exc
        if all(isinstance(item, tuple) and len(item) == 2 for item in items):
            pairs = [(label, source) for label, source in items]
        else:
            pairs = [(None, source) for source in items]

    normalized: list[tuple[Optional[str], Any]] = []
    for label, source in pairs:
        if label is not None:
            if not isinstance(label, str) or not label.strip():
                raise ValueError("metadata version labels must be non-empty strings")
            label = label.strip()
        normalized.append((label, source))
    return normalized


def unique_scope_labels(pairs: Iterable[tuple[Optional[str], str]]) -> list[tuple[str, str]]:
    """Validate explicit labels so no version silently overwrites another."""
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for label, source in pairs:
        if label is None:
            raise ValueError(
                "could not derive a metadata version label; pass an explicit "
                "mapping of label -> ODM root"
            )
        if label in seen:
            raise ValueError(
                f"duplicate metadata version label {label!r}; each version "
                "needs a distinct label so its inventory stays separate"
            )
        seen.add(label)
        result.append((label, source))
    return result


def safe_directory_name(label: str, used: set[str]) -> str:
    """Return a filesystem-safe, unique directory name for *label*.

    Labels are metadata-version identifiers and may contain ``/`` (OID URLs)
    or other separators.  The manifest written beside the directories keeps
    the exact label, so the mapping survives a round trip.
    """
    name = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in label)
    name = name.strip("._") or "version"
    candidate = name
    suffix = 2
    while candidate in used:
        candidate = f"{name}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate
