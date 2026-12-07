"""Occurrence-aware helpers for interleaved sequence groups.

The default xsdata bindings flatten interleaved sequence fields into
independent lists. This module keeps the original occurrence ordinal and the
per-occurrence state so callers can update a single value and re-emit XML
without losing whether another occurrence was absent, nil or set.

The helpers are opt-in. ``XmlParser`` and ``XmlSerializer`` only use them when
``preserve_occurrences`` is enabled in the corresponding config, or when using
the dedicated :class:`OccurrenceXmlParser` and
:class:`OccurrenceXmlSerializer` classes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Sequence

from xsdata.formats.dataclass.models.elements import XmlMeta, XmlVar
from xsdata.utils.namespaces import local_name


class _MissingType:
    """Sentinel for an occurrence that did not appear in the document."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING = _MissingType()


class OccurrenceState(StrEnum):
    """The state of a field in a single occurrence.

    Attributes:
        MISSING: The element did not appear at all.
        NIL: The element appeared with ``xsi:nil="true"``.
        VALUE: The element appeared with an actual value.
    """

    MISSING = "missing"
    NIL = "nil"
    VALUE = "value"

    @classmethod
    def from_value(cls, value: Any) -> OccurrenceState:
        """Return the occurrence state for the given field value.

        Args:
            value: The parsed or edited value.

        Returns:
            The occurrence state.
        """
        if is_missing(value):
            return cls.MISSING

        return cls.NIL if value is None else cls.VALUE


def occurrence_state(value: Any) -> OccurrenceState:
    """Return the occurrence state for the given value."""
    return OccurrenceState.from_value(value)


def is_missing(value: Any) -> bool:
    """Return whether the value is the missing-occurrence sentinel."""
    return value is MISSING


class OccurrenceList(list):
    """A list aligned by occurrence ordinal.

    Absent occurrences are represented by the :data:`MISSING` sentinel,
    explicit nil values by ``None`` and values by their parsed object. The
    list therefore keeps list indices equal to the anchor occurrence index.
    """

    def ensure(self, index: int) -> None:
        """Grow the list with missing values up to the given index."""
        while len(self) <= index:
            self.append(MISSING)

    def set_at(self, index: int, value: Any) -> None:
        """Assign a value at the given occurrence index."""
        self.ensure(index)
        self[index] = value

    def state_at(self, index: int) -> OccurrenceState:
        """Return the state at the given occurrence index."""
        if index >= len(self):
            return OccurrenceState.MISSING

        return occurrence_state(self[index])

    def mark_missing(self, index: int) -> None:
        """Mark the occurrence at the given index as missing."""
        self.set_at(index, MISSING)


@dataclass(frozen=True)
class AnchorGroup:
    """The configured columns that participate in one repeated group.

    Attributes:
        sequence: The shared sequence ordinal of the columns.
        anchor: The mandatory column that starts every occurrence.
        members: All columns that belong to the group.
        by_name: A mapping of model field name to column metadata.
    """

    sequence: int
    anchor: XmlVar
    members: tuple[XmlVar, ...]
    by_name: dict[str, XmlVar]

    @property
    def anchor_name(self) -> str:
        """Return the model field name of the anchor column."""
        return self.anchor.name

    @property
    def names(self) -> tuple[str, ...]:
        """Return the model field names of all group columns."""
        return tuple(var.name for var in self.members)


def find_anchor_groups(meta: XmlMeta) -> dict[int, AnchorGroup]:
    """Build the configured anchor groups for the given class metadata.

    A group is a shared non-empty ``sequence`` value. When no column
    declares the anchor explicitly, the first column in document order is
    used as the anchor for the opt-in mode.

    Args:
        meta: The class binding metadata.

    Returns:
        A mapping of sequence ordinal to anchor group.
    """
    groups: dict[int, AnchorGroup] = {}
    sequences: list[int] = []
    element_vars = meta.get_element_vars()
    for var in element_vars:
        if var.sequence is not None and var.is_element:
            sequence = int(var.sequence)
            if sequence not in sequences:
                sequences.append(sequence)

    for sequence in sequences:
        members = tuple(
            item
            for item in element_vars
            if item.sequence == sequence and item.is_element
        )
        anchor = next((item for item in members if item.anchor), members[0])

        groups[sequence] = AnchorGroup(
            sequence=sequence,
            anchor=anchor,
            members=members,
            by_name={item.name: item for item in members},
        )

    return groups


def find_group_for_var(
    groups: dict[int, AnchorGroup], var: XmlVar
) -> AnchorGroup | None:
    """Return the anchor group that contains the given variable."""
    if var.sequence is None:
        return None

    return groups.get(var.sequence)


def find_group_for_qname(
    meta: XmlMeta,
    groups: dict[int, AnchorGroup],
    qname: str,
) -> tuple[AnchorGroup, XmlVar] | None:
    """Return the anchor group and variable matching the given qname."""
    for var in meta.find_children(qname):
        group = find_group_for_var(groups, var)
        if group:
            return group, var

    return None


@dataclass
class UnattributedOccurrence:
    """A group column that appeared without a preceding anchor.

    Attributes:
        position: The document-order position of the element.
        qname: The qualified name of the element.
        name: The model field name matching the element, if any.
        value: The parsed value.
        state: The parsed occurrence state.
        reason: Why the value could not be attributed.
    """

    position: int
    qname: str
    name: str | None
    value: Any
    state: str
    reason: str = "no-anchor"

    @property
    def local_name(self) -> str:
        """Return the local name of the element."""
        return local_name(self.qname)

    @property
    def cannot_assign(self) -> bool:
        """Return whether the value cannot be assigned to an occurrence."""
        return True

    def as_dict(self) -> dict[str, Any]:
        """Return the record as a plain dictionary."""
        return {
            "position": self.position,
            "qname": self.qname,
            "name": self.name,
            "value": self.value,
            "state": self.state,
            "reason": self.reason,
        }


@dataclass
class OccurrenceRecord:
    """A single anchor occurrence and its original column states.

    Attributes:
        index: The zero-based real occurrence ordinal within its group.
        sequence: The shared sequence ordinal.
        group: The configured group metadata.
        anchor_name: The model field name of the anchor.
        anchor_value: The parsed anchor value.
        order: The document order of the columns that appeared.
        parsed_values: The values captured while parsing.
        parsed_states: The states captured while parsing.
    """

    index: int
    sequence: int
    group: AnchorGroup
    anchor_name: str
    anchor_value: Any
    order: list[str] = field(default_factory=list)
    parsed_values: dict[str, Any] = field(default_factory=dict)
    parsed_states: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Initialize every group column as missing."""
        for name in self.group.names:
            self.parsed_values.setdefault(name, MISSING)
            self.parsed_states.setdefault(name, OccurrenceState.MISSING.value)

    def record(self, name: str, value: Any) -> None:
        """Record a parsed column value and append it to document order."""
        self.parsed_values[name] = value
        self.parsed_states[name] = occurrence_state(value).value
        if name not in self.order:
            self.order.append(name)

    def state(self, name: str) -> OccurrenceState:
        """Return the original state of the given column."""
        return OccurrenceState(self.parsed_states[name])

    def states(self) -> dict[str, str]:
        """Return the original state of every group column."""
        return dict(self.parsed_states)

    def values(self) -> dict[str, Any]:
        """Return the original value of every group column."""
        return dict(self.parsed_values)

    def __getitem__(self, name: str) -> Any:
        """Return the original value of the given column."""
        return self.parsed_values[name]

    def as_dict(self) -> dict[str, Any]:
        """Return the record as a plain dictionary."""
        return {
            "index": self.index,
            "sequence": self.sequence,
            "anchor": self.anchor_name,
            "anchor_value": self.anchor_value,
            "order": list(self.order),
            "states": self.states(),
            "values": self.values(),
        }


@dataclass
class OccurrenceTable:
    """Occurrence records for one binding model instance.

    Attributes:
        clazz: The binding model class.
        groups: All anchor occurrences in parse order.
        unattributed: Group columns that appeared without an anchor.
        specs: The configured anchor groups keyed by sequence ordinal.
        owner: The model instance the table was attached to.
        edits: Explicit occurrence edits keyed by sequence, ordinal and column.
    """

    clazz: type | None = None
    groups: list[OccurrenceRecord] = field(default_factory=list)
    unattributed: list[UnattributedOccurrence] = field(default_factory=list)
    specs: dict[int, AnchorGroup] = field(default_factory=dict)
    owner: Any = field(default=None, repr=False)
    edits: dict[tuple[int, int, str], Any] = field(default_factory=dict)

    @property
    def occurrences(self) -> list[OccurrenceRecord]:
        """Return all anchor occurrences."""
        return self.groups

    @property
    def orphans(self) -> list[UnattributedOccurrence]:
        """Return the unattributed group columns."""
        return self.unattributed

    def records(self, sequence: int | None = None) -> list[OccurrenceRecord]:
        """Return occurrences, optionally filtered by sequence ordinal."""
        if sequence is None:
            return list(self.groups)

        return [record for record in self.groups if record.sequence == sequence]

    def group_for_var(self, var: XmlVar) -> AnchorGroup | None:
        """Return the configured group containing the given variable."""
        return find_group_for_var(self.specs, var)

    def __getitem__(self, index: int) -> OccurrenceRecord:
        """Return the occurrence with the given real occurrence ordinal."""
        records = self.records()
        if index < 0 or index >= len(records):
            raise IndexError(f"Occurrence index out of range: {index}")

        return records[index]

    def __len__(self) -> int:
        """Return the number of anchor occurrences."""
        return len(self.groups)

    def find_record(
        self,
        index: int,
        sequence: int | None = None,
    ) -> OccurrenceRecord:
        """Return the occurrence record for the given ordinal.

        Args:
            index: The zero-based real occurrence ordinal.
            sequence: The group sequence ordinal, defaults to the first group.

        Returns:
            The occurrence record.

        Raises:
            IndexError: If the occurrence ordinal is out of range.
        """
        if sequence is None:
            sequence = next(iter(self.specs), None)

        records = self.records(sequence)
        if index < 0 or index >= len(records):
            raise IndexError(f"Occurrence index out of range: {index}")

        return records[index]

    def edited(self, record: OccurrenceRecord, name: str) -> tuple[bool, Any]:
        """Return whether and which edited value exists for a column."""
        key = (record.sequence, record.index, name)
        if key in self.edits:
            return True, self.edits[key]

        return False, None

    def output_value(
        self,
        obj: Any,
        record: OccurrenceRecord,
        name: str,
    ) -> Any:
        """Return the value to emit for a column of an occurrence.

        Explicit edits win. List columns read the model value at the
        occurrence ordinal. Scalar columns keep the originally parsed value
        for every occurrence after the first, and read the live model value
        for the first occurrence. The anchor always emits its original value
        unless explicitly edited.

        Args:
            obj: The model instance.
            record: The occurrence record.
            name: The model field name.

        Returns:
            The value to emit or :data:`MISSING` when it should be skipped.
        """
        edited, value = self.edited(record, name)
        if edited:
            return value

        var = record.group.by_name.get(name)
        if var is None or obj is None:
            return record.parsed_values.get(name, MISSING)

        values = getattr(obj, var.name, MISSING)
        if name == record.anchor_name:
            if var.list_element and isinstance(values, (list, tuple)):
                return values[record.index] if record.index < len(values) else MISSING

            return record.anchor_value

        if var.list_element and isinstance(values, (list, tuple)):
            return values[record.index] if record.index < len(values) else MISSING

        if isinstance(values, OccurrenceList):
            return values[record.index] if record.index < len(values) else MISSING

        if record.index != 0:
            return record.parsed_values.get(name, MISSING)

        if record.parsed_states.get(name) == OccurrenceState.MISSING.value:
            return MISSING

        return values if values is not MISSING else MISSING

    def live_value(
        self,
        obj: Any,
        record: OccurrenceRecord,
        name: str,
    ) -> Any:
        """Return the current value for a column of an occurrence.

        Explicit edits take precedence. List columns are read by occurrence
        ordinal. Scalar columns only carry one Python value, so every
        occurrence after the first reports its originally parsed value,
        matching what the serializer emits.

        Args:
            obj: The model instance.
            record: The occurrence record.
            name: The model field name.

        Returns:
            The live value or :data:`MISSING` when the column is absent.
        """
        edited, value = self.edited(record, name)
        if edited:
            return value

        var = record.group.by_name.get(name)
        if var is None or obj is None:
            return record.parsed_values.get(name, MISSING)

        values = getattr(obj, var.name, MISSING)
        if var.list_element and isinstance(values, (list, tuple)):
            return values[record.index] if record.index < len(values) else MISSING

        if isinstance(values, OccurrenceList):
            return values[record.index] if record.index < len(values) else MISSING

        if record.index != 0:
            return record.parsed_values.get(name, MISSING)

        if record.parsed_states.get(name) == OccurrenceState.MISSING.value:
            return MISSING

        return values if values is not MISSING else MISSING

    def live_state(
        self,
        obj: Any,
        record: OccurrenceRecord,
        name: str,
    ) -> OccurrenceState:
        """Return the current edited state for a column of an occurrence."""
        return occurrence_state(self.live_value(obj, record, name))

    def set_value(
        self,
        index: int,
        name: str,
        value: Any,
        obj: Any = None,
        sequence: int | None = None,
    ) -> None:
        """Set a column value by real occurrence ordinal.

        Args:
            index: The zero-based real occurrence ordinal.
            name: The model field name.
            value: The new value, or :data:`MISSING` for an absent element.
            obj: The model instance, defaults to the attached owner.
            sequence: The group sequence ordinal, defaults to the first group.

        Raises:
            ValueError: If the column does not belong to the group.
        """
        record = self.find_record(index, sequence)
        if name not in record.group.by_name:
            raise ValueError(f"Unknown group column: {name}")

        self.edits[(record.sequence, record.index, name)] = value
        target = obj if obj is not None else self.owner
        if target is None:
            return

        var = record.group.by_name[name]
        values = getattr(target, var.name, MISSING)
        if var.list_element:
            if not isinstance(values, OccurrenceList):
                values = OccurrenceList(values if isinstance(values, list) else [])
                setattr(target, var.name, values)
            values.set_at(record.index, value)
        elif record.index == 0:
            setattr(target, var.name, None if is_missing(value) else value)
        elif values is None:
            setattr(target, var.name, None if is_missing(value) else value)
        elif not isinstance(values, OccurrenceList):
            values = OccurrenceList([values])
            setattr(target, var.name, values)
            values.set_at(record.index, value)

    def mark_missing(
        self,
        index: int,
        name: str,
        obj: Any = None,
        sequence: int | None = None,
    ) -> None:
        """Mark a column value as absent by real occurrence ordinal."""
        self.set_value(index, name, MISSING, obj, sequence)

    def is_present(self, record: OccurrenceRecord, name: str) -> bool:
        """Return whether the column should be emitted for the occurrence."""
        return not is_missing(self.live_value(self.owner, record, name))

    def output_names(
        self,
        record: OccurrenceRecord,
        obj: Any = None,
    ) -> list[str]:
        """Return the group column order to emit for an occurrence.

        The anchor is always first. Columns that originally appeared keep
        their relative order. Columns that were absent stay absent unless
        they have an explicit edit or a live list value at this ordinal;
        newly set columns follow in metadata order.

        Args:
            record: The occurrence record.
            obj: The model instance, used to detect direct list edits.

        Returns:
            The ordered column names to emit.
        """
        names = [name for name in record.order if name != record.anchor_name]
        target = obj if obj is not None else self.owner
        for name in record.group.names:
            if name == record.anchor_name or name in names:
                continue

            if self.is_live_present(target, record, name):
                names.append(name)

        return [record.anchor_name, *names]

    def is_live_present(
        self,
        obj: Any,
        record: OccurrenceRecord,
        name: str,
    ) -> bool:
        """Return whether an originally absent column now has a value.

        Args:
            obj: The model instance.
            record: The occurrence record.
            name: The model field name.

        Returns:
            Whether the column should be emitted.
        """
        edited, value = self.edited(record, name)
        if edited:
            return not is_missing(value)

        var = record.group.by_name.get(name)
        if var is None or obj is None:
            return False

        values = getattr(obj, var.name, MISSING)
        if var.list_element and isinstance(values, (list, tuple)):
            return record.index < len(values) and not is_missing(values[record.index])

        if isinstance(values, OccurrenceList):
            return record.index < len(values) and not is_missing(values[record.index])

        return record.index == 0 and values is not None and values is not MISSING

    def rows(self, obj: Any = None, live: bool = False) -> list[dict[str, Any]]:
        """Return a readable table with one row per occurrence.

        Each row includes the per-column values/states keyed by the real
        ``[sequence,index,column]`` occurrence address, so identical display
        anchor values never collapse occurrences.

        Args:
            obj: The current model instance. When omitted the original
                parsed values are returned.
            live: Use the current edited model values instead of the
                original parsed values.

        Returns:
            A list of row dictionaries.
        """
        target = obj if obj is not None else self.owner
        result: list[dict[str, Any]] = []

        for record in self.groups:
            row: dict[str, Any] = {
                "sequence": record.sequence,
                "index": record.index,
                "occurrence": f"{record.sequence}:{record.index}",
                "anchor": record.anchor_name,
                "anchor_value": record.anchor_value,
                "values": {},
                "states": {},
                "state_keys": {},
            }

            for name in record.group.names:
                value = (
                    self.live_value(target, record, name)
                    if live
                    else record.parsed_values.get(name, MISSING)
                )
                state = occurrence_state(value).value
                key = f"{record.sequence}:{record.index}:{name}"
                row[name] = value
                row["values"][name] = value
                row["states"][name] = state
                row["state_keys"][key] = state

            result.append(row)

        for record in self.unattributed:
            result.append(
                {
                    "sequence": None,
                    "index": None,
                    "occurrence": None,
                    "anchor": None,
                    "anchor_value": None,
                    "name": record.name,
                    "value": record.value,
                    "state": record.state,
                    "unattributed": True,
                    "cannot_assign": True,
                    "reason": record.reason,
                    "values": {record.name: record.value} if record.name else {},
                    "states": {record.name: record.state} if record.name else {},
                    "state_keys": {},
                }
            )

        return result

    def snapshot(self) -> list[dict[str, Any]]:
        """Return the original parsed occurrence table."""
        return self.rows()

    def live_rows(self) -> list[dict[str, Any]]:
        """Return the current edited occurrence table."""
        return self.rows(self.owner, live=True)

    def flat_rows(self, live: bool = False) -> list[dict[str, Any]]:
        """Return one row per occurrence column.

        Args:
            live: Use the current edited model values.

        Returns:
            A list of flat occurrence rows.
        """
        rows = self.rows(live=live)
        result: list[dict[str, Any]] = []
        for row in rows:
            for name, value in row.get("values", {}).items():
                result.append(
                    {
                        "occurrence": row.get("occurrence"),
                        "sequence": row.get("sequence"),
                        "index": row.get("index"),
                        "anchor": row.get("anchor"),
                        "anchor_value": row.get("anchor_value"),
                        "column": name,
                        "value": value,
                        "state": row["states"][name],
                        "unattributed": row.get("unattributed", False),
                        "reason": row.get("reason"),
                    }
                )

        return result

    def to_markdown(self, live: bool = False) -> str:
        """Render the occurrence table as Markdown.

        Args:
            live: Render edited values instead of the original parsed ones.

        Returns:
            A Markdown table.
        """
        rows = self.rows(live=live)
        names: list[str] = []
        for row in rows:
            for name in row.get("values", {}):
                if name not in names:
                    names.append(name)

        header = ["occurrence", "anchor", *names, "cannot_assign"]
        lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join("---" for _ in header) + " |",
        ]

        for row in rows:
            if row.get("unattributed"):
                occurrence = f"unattributed@{row.get('value')!s}"
                anchor = "-"
            else:
                occurrence = row["occurrence"]
                anchor = f"{row['anchor']}={row['anchor_value']}"

            cells = []
            for name in names:
                state = row.get("states", {}).get(name, OccurrenceState.MISSING)
                if name not in row.get("values", {}):
                    cells.append("")
                elif state == OccurrenceState.MISSING.value:
                    cells.append("-")
                elif state == OccurrenceState.NIL.value:
                    cells.append("<nil>")
                else:
                    cells.append(str(row.get("values", {}).get(name)))

            can_assign = "no" if row.get("unattributed") else "yes"
            lines.append(
                "| " + " | ".join([occurrence, anchor, *cells, can_assign]) + " |"
            )

        return "\n".join(lines)


ATTR = "__xsdata_occurrences__"


def attach_occurrence_table(obj: Any, table: OccurrenceTable) -> OccurrenceTable:
    """Attach the occurrence table to a binding model instance."""
    table.owner = obj
    try:
        setattr(obj, ATTR, table)
    except (AttributeError, TypeError):
        pass

    return table


def get_occurrence_table(obj: Any) -> OccurrenceTable | None:
    """Return the occurrence table attached to a binding model instance."""
    return getattr(obj, ATTR, None)


occurrence_table = get_occurrence_table
table_for = get_occurrence_table


def set_occurrence_value(
    obj: Any,
    index: int,
    name: str,
    value: Any,
    sequence: int | None = None,
) -> None:
    """Set an occurrence value through the attached table.

    Args:
        obj: The model instance.
        index: The zero-based real occurrence ordinal.
        name: The model field name.
        value: The new value.
        sequence: The group sequence ordinal, defaults to the first group.

    Raises:
        ValueError: If the object has no occurrence table.
    """
    table = get_occurrence_table(obj)
    if table is None:
        raise ValueError("Object has no occurrence table")

    table.set_value(index, name, value, obj, sequence)


def state_rows(table: OccurrenceTable) -> list[dict[str, Any]]:
    """Return the original occurrence state table."""
    return table.rows()


def render_state_table(table: OccurrenceTable, live: bool = False) -> str:
    """Render the occurrence state table as Markdown."""
    return table.to_markdown(live=live)


def occurrence_enabled(config: Any) -> bool:
    """Return whether occurrence-aware handling is enabled in a config.

    Several aliases are accepted to keep the option discoverable while the
    long-form name remains the canonical one.

    Args:
        config: A parser or serializer config instance.

    Returns:
        The boolean result.
    """
    return bool(
        getattr(config, "occurrence_mode", False)
        or getattr(config, "preserve_occurrences", False)
        or getattr(config, "preserve_occurrence_state", False)
        or getattr(config, "sequence_occurrences", False)
        or getattr(config, "preserve_sequence_occurrences", False)
    )


def resolve_anchor_groups(
    meta: XmlMeta,
    config: Any = None,
) -> dict[int, AnchorGroup]:
    """Return the group specs active for the given class and config.

    Occurrence handling is opt-in through the config flag or the dedicated
    parser/serializer classes. Without that selection the default
    parser/serializer behavior is preserved, even if the model declares an
    anchor column. Within occurrence mode, a declared anchor is used when
    present, otherwise the first group column in metadata order is the
    anchor.

    Args:
        meta: The class binding metadata.
        config: The parser or serializer config instance.

    Returns:
        A mapping of sequence ordinal to anchor group.
    """
    if not occurrence_enabled(config):
        return {}

    return find_anchor_groups(meta)


def sequence_names(group: AnchorGroup, values: Sequence[Any]) -> list[str]:
    """Return the present column names for a sequence of occurrence values."""
    names: list[str] = []
    for name, value in zip(group.names, values):
        if not is_missing(value):
            names.append(name)

    return names
