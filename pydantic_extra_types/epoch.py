from __future__ import annotations

import datetime
import hashlib
import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any

import pydantic_core.core_schema
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, GetJsonSchemaHandler, field_validator, model_validator
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, core_schema
from typing_extensions import Self

EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)

WINDOW_START_SECONDS = Decimal('-3')
"""Inclusive start of the backfill window, in seconds relative to the Unix epoch."""

WINDOW_END_SECONDS = Decimal('3')
"""Inclusive end of the backfill window, in seconds relative to the Unix epoch."""

_SECONDS = 's'
_MILLISECONDS = 'ms'
_MILLISECONDS_PER_SECOND = Decimal(1000)
_UNIT_BITS: dict[str, int] = {_SECONDS: 0, _MILLISECONDS: 1}
_BITS_UNIT: dict[int, str] = {0: _SECONDS, 1: _MILLISECONDS}


class _Base(datetime.datetime):
    TYPE: str = ''
    SCHEMA: pydantic_core.core_schema.CoreSchema

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        field_schema: dict[str, Any] = {}
        field_schema.update(type=cls.TYPE, format='date-time')
        return field_schema

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: Callable[[Any], CoreSchema]
    ) -> core_schema.CoreSchema:
        return core_schema.with_info_after_validator_function(
            cls._validate,
            cls.SCHEMA,
            serialization=core_schema.wrap_serializer_function_ser_schema(cls._f, return_schema=cls.SCHEMA),
        )

    @classmethod
    def _validate(cls, __input_value: Any, /, _: Any) -> datetime.datetime:
        try:
            # math.isfinite() itself raises OverflowError for an int too large to
            # convert to a float, so it has to run inside the try block too.
            finite = math.isfinite(__input_value)
        except OverflowError as e:
            raise ValueError('timestamp is out of the supported datetime range') from e
        if not finite:
            raise ValueError('timestamp must be a finite number')
        try:
            return EPOCH + datetime.timedelta(seconds=__input_value)
        except (OverflowError, OSError) as e:
            # A too-large timestamp (e.g. a JS millisecond epoch fed to a seconds field)
            # overflows past datetime.max and raises OverflowError, which is not a
            # ValueError subclass and so escapes as a raw exception instead of a
            # pydantic ValidationError. Convert it so callers can handle it normally.
            raise ValueError('timestamp is out of the supported datetime range') from e

    @classmethod
    def _f(cls, value: Any, serializer: Callable[[Any], Any]) -> Any:  # pragma: no cover
        raise NotImplementedError(cls)


class Number(_Base):
    """epoch.Number parses unix timestamp as float and converts it to datetime.

    ```py
    from pydantic import BaseModel

    from pydantic_extra_types import epoch


    class LogEntry(BaseModel):
        timestamp: epoch.Number


    logentry = LogEntry(timestamp=1.1)
    print(logentry)
    # > timestamp=datetime.datetime(1970, 1, 1, 0, 0, 1, 100000, tzinfo=datetime.timezone.utc)
    ```
    """

    TYPE = 'number'
    SCHEMA = core_schema.float_schema()

    @classmethod
    def _f(cls, value: Any, serializer: Callable[[float], float]) -> float:
        ts = value.timestamp()
        return serializer(ts)


class Integer(_Base):
    """epoch.Integer parses unix timestamp as integer and converts it to datetime.

    ```
    ```py
    from pydantic import BaseModel

    from pydantic_extra_types import epoch

    class LogEntry(BaseModel):
        timestamp: epoch.Integer

    logentry = LogEntry(timestamp=1)
    print(logentry)
    #> timestamp=datetime.datetime(1970, 1, 1, 0, 0, 1, tzinfo=datetime.timezone.utc)
    ```
    """

    TYPE = 'integer'
    SCHEMA = core_schema.int_schema()

    @classmethod
    def _f(cls, value: Any, serializer: Callable[[int], int]) -> int:
        ts = value.timestamp()
        return serializer(int(ts))


class Unit(str, Enum):
    """The unit used by every value on a backfill page."""

    SECONDS = 's'
    MILLISECONDS = 'ms'


class Bucket(str, Enum):
    """The warehouse bucket a confirmed sample falls into."""

    EARLY = 'early'
    MIDDLE = 'middle'
    LATE = 'late'


def _decimal(value: int | float | Decimal | str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError('boolean values are not timestamps')
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('timestamp must be a finite number')
        result = Decimal(str(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as e:
            raise ValueError(f'invalid decimal value: {value!r}') from e
    else:
        raise ValueError(f'expected a number, got {type(value).__name__}')
    if not result.is_finite():
        raise ValueError('timestamp must be a finite number')
    return result


def _raw_value(value: Any) -> int | float:
    number = _decimal(value)
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _decimal_seconds(value: Any) -> Decimal:
    if isinstance(value, datetime.datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=datetime.timezone.utc)
        delta = moment - EPOCH
        return Decimal(delta.days * 86_400 + delta.seconds) + Decimal(delta.microseconds) / Decimal(1_000_000)
    return _decimal(value)


def _decimal_str(value: Decimal) -> str:
    value = value.normalize()
    if value == 0:
        return '0'
    if value == value.to_integral_value():
        return str(value.quantize(Decimal(1)))
    text = format(value, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


def _unit(value: Any) -> Unit | None:
    if isinstance(value, Unit):
        return value
    if value is None:
        return None
    text = (value.value if isinstance(value, Enum) else str(value)).strip().lower()
    if text.startswith('unit.'):
        text = text.split('.', 1)[1].lower()
    if text in {'s', 'sec', 'secs', 'second', 'seconds'}:
        return Unit.SECONDS
    if text in {'ms', 'msec', 'msecs', 'milli', 'millis', 'millisecond', 'milliseconds'}:
        return Unit.MILLISECONDS
    raise ValueError(f'unknown epoch unit: {value!r}')


def _time_for(value: Decimal, unit: str) -> Decimal:
    return value if unit == Unit.SECONDS.value else value / _MILLISECONDS_PER_SECOND


def _in_window(value: Decimal) -> bool:
    return WINDOW_START_SECONDS <= value <= WINDOW_END_SECONDS


def _bucket(value: Decimal) -> Bucket:
    if value < Decimal('-1'):
        return Bucket.EARLY
    if value < Decimal('1'):
        return Bucket.MIDDLE
    return Bucket.LATE


class Row(BaseModel):
    """One `row -> raw value` entry reported by a device page."""

    model_config = ConfigDict(populate_by_name=True, extra='ignore')

    row: int = Field(validation_alias=AliasChoices('row', 'line', 'line_no', 'row_no', 'number', 'index'))
    value: int | float = Field(validation_alias=AliasChoices('value', 'raw', 'reported', 'reading'))

    @model_validator(mode='before')
    @classmethod
    def _before(cls, data: Any) -> Any:
        if isinstance(data, Row):
            return data
        if isinstance(data, (list, tuple)) and len(data) == 2:
            return {'row': data[0], 'value': data[1]}
        return data

    @field_validator('value', mode='before')
    @classmethod
    def _value(cls, value: Any) -> int | float:
        return _raw_value(value)


class Page(BaseModel):
    """A backfill page reported by a collection device.

    A page has one unit for all of its values. When `unit` is omitted the values may
    be seconds or integer milliseconds; the ledger keeps both interpretations until
    the overlap with other pages or a calibration narrows it down to one.
    """

    model_config = ConfigDict(populate_by_name=True, extra='ignore')

    device: str | None = Field(default=None, validation_alias=AliasChoices('device', 'device_id', 'source'))
    page: str = Field(validation_alias=AliasChoices('page', 'page_no', 'page_number', 'number', 'id'))
    unit: Unit | None = Field(default=None, validation_alias=AliasChoices('unit', 'units', 'time_unit'))
    rows: list[Row] = Field(
        default_factory=list, validation_alias=AliasChoices('rows', 'values', 'entries', 'lines', 'samples')
    )

    @model_validator(mode='before')
    @classmethod
    def _before(cls, data: Any) -> Any:
        if isinstance(data, Page):
            return data
        if not isinstance(data, Mapping):
            raise ValueError('a page must be a mapping')
        data = dict(data)
        rows = data.get('rows', data.get('values', data.get('entries', data.get('lines', data.get('samples')))))
        if isinstance(rows, Mapping):
            converted: list[Any] = []
            for key, value in rows.items():
                if isinstance(value, Mapping):
                    item = dict(value)
                    item.setdefault('row', key)
                    converted.append(item)
                elif isinstance(value, (list, tuple)) and len(value) == 2:
                    converted.append({'row': key, 'value': value[1]})
                else:
                    converted.append({'row': key, 'value': value})
            data['rows'] = converted
        elif isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
            data['rows'] = list(rows)
        page = data.get('page', data.get('page_no', data.get('page_number', data.get('number', data.get('id')))))
        if page is not None and not isinstance(page, bool):
            data['page'] = str(page)
        return data

    @field_validator('unit', mode='before')
    @classmethod
    def _unit(cls, value: Any) -> Unit | None:
        return _unit(value)

    @field_validator('device', mode='before')
    @classmethod
    def _device(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError('device must be a string')
        return str(value)

    @model_validator(mode='after')
    def _unique_rows(self) -> Self:
        seen: set[int] = set()
        for row in self.rows:
            if row.row in seen:
                raise ValueError(f'row {row.row} appears more than once on page {self.page!r}')
            seen.add(row.row)
        return self

    def row_values(self) -> dict[int, int | float]:
        """Return `row -> reported value` for this page."""
        return {row.row: row.value for row in self.rows}

    @classmethod
    def from_rows(
        cls,
        page: str | int,
        rows: Mapping[int, int | float] | Iterable[tuple[int, int | float]],
        *,
        device: str | None = None,
        unit: Unit | str | None = None,
    ) -> Self:
        return cls(device=device, page=page, unit=_unit(unit), rows=rows)


class Calibration(BaseModel):
    """A timing correction pinning one reported row to an absolute second.

    `time` is a decimal number of seconds relative to the Unix epoch and is stored
    as a string so JSON round-trips stay exact.
    """

    model_config = ConfigDict(populate_by_name=True, extra='ignore')

    device: str | None = Field(default=None, validation_alias=AliasChoices('device', 'device_id', 'source'))
    page: str = Field(validation_alias=AliasChoices('page', 'page_no', 'page_number', 'number', 'id'))
    row: int = Field(validation_alias=AliasChoices('row', 'line', 'line_no', 'row_no', 'index'))
    time: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            'time', 'at', 'timestamp', 'instant', 'seconds', 'epoch', 'corrected_to', 'value'
        ),
    )

    @model_validator(mode='before')
    @classmethod
    def _before(cls, data: Any) -> Any:
        if isinstance(data, Calibration):
            return data
        if isinstance(data, (list, tuple)):
            if len(data) == 3:
                return {'page': data[0], 'row': data[1], 'time': data[2]}
            if len(data) == 4:
                return {'device': data[0], 'page': data[1], 'row': data[2], 'time': data[3]}
        if isinstance(data, Mapping):
            data = dict(data)
            page = data.get('page', data.get('page_no', data.get('page_number', data.get('number', data.get('id')))))
            if page is not None and not isinstance(page, bool):
                data['page'] = str(page)
            return data
        return data

    @field_validator('device', mode='before')
    @classmethod
    def _device(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError('device must be a string')
        return str(value)

    @field_validator('time', mode='before')
    @classmethod
    def _time(cls, value: Any) -> str | None:
        if value is None:
            return None
        return _decimal_str(_decimal_seconds(value))

    @property
    def seconds(self) -> Decimal | None:
        return None if self.time is None else Decimal(self.time)


class Correction(BaseModel):
    """An atomic correction: withdraw old calibrations and adopt new ones together."""

    model_config = ConfigDict(populate_by_name=True, extra='ignore')

    device: str | None = Field(default=None, validation_alias=AliasChoices('device', 'device_id', 'source'))
    withdraw: list[Calibration] = Field(
        default_factory=list, validation_alias=AliasChoices('withdraw', 'withdraws', 'retract', 'retracts', 'remove')
    )
    apply: list[Calibration] = Field(
        default_factory=list, validation_alias=AliasChoices('apply', 'adopt', 'add', 'corrections', 'calibrations')
    )

    @model_validator(mode='before')
    @classmethod
    def _before(cls, data: Any) -> Any:
        if isinstance(data, Correction):
            return data
        if isinstance(data, Mapping):
            data = dict(data)
            for key in ('withdraw', 'withdraws', 'retract', 'retracts', 'remove'):
                if (
                    key in data
                    and isinstance(data[key], (Mapping, Calibration, tuple, list))
                    and not isinstance(data[key], list)
                ):
                    data['withdraw'] = [data[key]]
                    break
            for key in ('apply', 'adopt', 'add', 'corrections', 'calibrations'):
                if (
                    key in data
                    and isinstance(data[key], (Mapping, Calibration, tuple))
                    and not isinstance(data[key], list)
                ):
                    data['apply'] = [data[key]]
                    break
            return data
        return data

    @field_validator('device', mode='before')
    @classmethod
    def _device(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError('device must be a string')
        return str(value)


class PageState(BaseModel):
    """A page currently held by a ledger, including its latest revision."""

    model_config = ConfigDict(populate_by_name=True, extra='ignore')

    device: str
    page: str
    unit: Unit | None = None
    rows: list[Row] = Field(default_factory=list)
    revision: int = 1
    resolved_unit: Unit | None = None

    def row_values(self) -> dict[int, int | float]:
        return {row.row: row.value for row in self.rows}


class SourceRef(BaseModel):
    """The page and original reported value a record was derived from."""

    page: str
    value: int | float


class CommittedRecord(BaseModel):
    """A row whose time is identical under every feasible interpretation."""

    device: str
    row: int
    time: str
    bucket: Bucket
    value: int | float
    sources: list[SourceRef] = Field(default_factory=list)


class PendingRecord(BaseModel):
    """A row that is still ambiguous and has not been committed."""

    device: str
    row: int
    times: list[str] = Field(default_factory=list)
    buckets: list[Bucket] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)


class RetractedRecord(BaseModel):
    """A previously committed row that is no longer in the warehouse."""

    device: str
    row: int
    reason: str
    time: str | None = None
    bucket: Bucket | None = None
    sources: list[SourceRef] = Field(default_factory=list)


class Change(BaseModel):
    """One net row change produced by an accepted input."""

    op: str
    device: str
    row: int
    time: str | None = None
    bucket: Bucket | None = None
    previous_time: str | None = None
    previous_bucket: Bucket | None = None
    reason: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)


class Conflict(BaseModel):
    """A refused page, calibration or correction."""

    kind: str
    message: str
    device: str | None = None
    page: str | None = None
    row: int | None = None


class ReceiveResult(BaseModel):
    """The outcome of feeding one input into a ledger."""

    kind: str
    status: str
    changes: list[Change] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    pending: list[PendingRecord] = Field(default_factory=list)
    committed: list[CommittedRecord] = Field(default_factory=list)
    retracted: list[RetractedRecord] = Field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.changes)

    @property
    def ok(self) -> bool:
        return not self.conflicts


class EpochConflict(ValueError):
    """Raised when a ledger input cannot be reconciled."""

    def __init__(self, conflicts: Sequence[Conflict]) -> None:
        self.conflicts = list(conflicts)
        super().__init__('; '.join(conflict.message for conflict in self.conflicts))


@dataclass
class _PageData:
    device: str
    page: str
    rows: dict[int, int | float]
    unit: str | None
    revision: int = 1


@dataclass(frozen=True)
class _Pin:
    device: str
    page: str
    row: int
    time: Decimal


def _canonical_value(value: int | float) -> str:
    return _decimal_str(Decimal(str(value)))


def _values_are_integral(values: Iterable[int | float]) -> bool:
    return all(Decimal(str(value)) == Decimal(str(value)).to_integral_value() for value in values)


def _device_name(device: Any) -> str:
    return '' if device is None else str(device)


def _page_key(device: Any, page: Any) -> tuple[str, str]:
    return (_device_name(device), str(page))


def _page_time(value: Decimal, unit: str) -> Decimal:
    return value / _MILLISECONDS_PER_SECOND if unit == _MILLISECONDS else value


def _single_unit(mask: int | None) -> str | None:
    if mask == 1 << _UNIT_BITS[_SECONDS]:
        return _SECONDS
    if mask == 1 << _UNIT_BITS[_MILLISECONDS]:
        return _MILLISECONDS
    return None


def _page_domain(page: _PageData) -> int:
    values = list(page.rows.values())
    domain = 0
    units = [page.unit] if page.unit is not None else [_SECONDS, _MILLISECONDS]
    for unit in units:
        if unit is None:
            continue
        if page.unit is None and unit == _MILLISECONDS and not _values_are_integral(values):
            continue
        if all(_in_window(_page_time(Decimal(str(value)), unit)) for value in values):
            domain |= 1 << _UNIT_BITS[unit]
    return domain


def _pair_relation(first: _PageData, second: _PageData, first_domain: int, second_domain: int) -> int:
    allowed = 0
    for first_unit in (_SECONDS, _MILLISECONDS):
        if not first_domain & (1 << _UNIT_BITS[first_unit]):
            continue
        for second_unit in (_SECONDS, _MILLISECONDS):
            if not second_domain & (1 << _UNIT_BITS[second_unit]):
                continue
            for row, first_value in first.rows.items():
                if row not in second.rows:
                    continue
                if _page_time(Decimal(str(first_value)), first_unit) != _page_time(
                    Decimal(str(second.rows[row])), second_unit
                ):
                    break
            else:
                allowed |= 1 << (_UNIT_BITS[first_unit] << 1 | _UNIT_BITS[second_unit])
    return allowed


class _TwoSat:
    """A small 2-SAT solver for the two possible units of each page.

    Literal `2 * variable + value` means "variable has unit bit `value`".
    """

    def __init__(self, variables: int) -> None:
        self.variables = variables
        self.graph: list[list[int]] = [[] for _ in range(2 * variables)]

    def add_clause(self, first: int, second: int | None = None) -> None:
        second = first if second is None else second
        self.graph[first ^ 1].append(second)
        self.graph[second ^ 1].append(first)

    def _components(self, graph: list[list[int]]) -> list[int]:
        size = len(graph)
        order: list[int] = []
        seen = [False] * size
        for root in range(size):
            if seen[root]:
                continue
            stack: list[tuple[int, int]] = [(root, 0)]
            seen[root] = True
            while stack:
                node, position = stack[-1]
                if position < len(graph[node]):
                    neighbour = graph[node][position]
                    stack[-1] = (node, position + 1)
                    if not seen[neighbour]:
                        seen[neighbour] = True
                        stack.append((neighbour, 0))
                else:
                    stack.pop()
                    order.append(node)
        reverse: list[list[int]] = [[] for _ in range(size)]
        for node, neighbours in enumerate(graph):
            for neighbour in neighbours:
                reverse[neighbour].append(node)
        component = [-1] * size
        current = 0
        for node in reversed(order):
            if component[node] != -1:
                continue
            component[node] = current
            pending = [node]
            while pending:
                member = pending.pop()
                for neighbour in reverse[member]:
                    if component[neighbour] == -1:
                        component[neighbour] = current
                        pending.append(neighbour)
            current += 1
        return component

    def satisfiable(self) -> bool:
        component = self._components(self.graph)
        return all(component[2 * variable] != component[2 * variable + 1] for variable in range(self.variables))

    def _reaches(self, start: int, target: int) -> bool:
        seen = [False] * len(self.graph)
        seen[start] = True
        stack = [start]
        while stack:
            node = stack.pop()
            if node == target:
                return True
            for neighbour in self.graph[node]:
                if not seen[neighbour]:
                    seen[neighbour] = True
                    stack.append(neighbour)
        return False

    def possible(self) -> list[int]:
        result = [0] * self.variables
        for variable in range(self.variables):
            for value in (0, 1):
                literal = 2 * variable + value
                if not self._reaches(literal, literal ^ 1):
                    result[variable] |= 1 << value
        return result


@dataclass
class _Evaluation:
    units: dict[tuple[str, str], int]
    times: dict[tuple[str, int], set[Decimal]]
    rows: dict[tuple[str, int], list[SourceRef]]
    values: dict[tuple[str, int], int | float]


def _apply_pins(
    pages: Mapping[tuple[str, str], _PageData],
    pins: Mapping[tuple[str, str, int], _Pin],
    domains: dict[tuple[str, str], int],
) -> bool:
    for pin in pins.values():
        key = (pin.device, pin.page)
        page = pages.get(key)
        if page is None or pin.row not in page.rows:
            continue
        value = Decimal(str(page.rows[pin.row]))
        allowed = 0
        for unit in (_SECONDS, _MILLISECONDS):
            if _page_time(value, unit) == pin.time:
                allowed |= 1 << _UNIT_BITS[unit]
        domains[key] &= allowed
        if domains[key] == 0:
            return False
    return True


def _build_solver(
    pages: Mapping[tuple[str, str], _PageData], nodes: list[tuple[str, str]], domains: Mapping[tuple[str, str], int]
) -> _TwoSat | None:
    index = {key: position for position, key in enumerate(nodes)}
    solver = _TwoSat(len(nodes))
    for key in nodes:
        domain = domains[key]
        if not domain & 0b01:
            solver.add_clause(2 * index[key] + 1)
        if not domain & 0b10:
            solver.add_clause(2 * index[key])
    for position, first in enumerate(nodes):
        for second in nodes[position + 1 :]:
            relation = _pair_relation(pages[first], pages[second], domains[first], domains[second])
            if relation == 0:
                return None
            for first_unit in (0, 1):
                for second_unit in (0, 1):
                    if relation & (1 << (first_unit << 1 | second_unit)):
                        continue
                    solver.add_clause(
                        2 * index[first] + (1 - first_unit),
                        2 * index[second] + (1 - second_unit),
                    )
    return solver


def _possible_units(
    pages: Mapping[tuple[str, str], _PageData],
    pins: Mapping[tuple[str, str, int], _Pin],
    keys: list[tuple[str, str]],
    domains: Mapping[tuple[str, str], int],
) -> dict[tuple[str, str], int] | None:
    device_keys: dict[str, list[tuple[str, str]]] = {}
    for key in keys:
        device_keys.setdefault(key[0], []).append(key)

    possible: dict[tuple[str, str], int] = {}
    for nodes in device_keys.values():
        nodes = sorted(nodes)
        solver = _build_solver(pages, nodes, domains)
        if solver is None or not solver.satisfiable():
            return None
        for key, bits in zip(nodes, solver.possible()):
            possible[key] = bits
    return possible


def _collect_rows(
    pages: Mapping[tuple[str, str], _PageData], keys: list[tuple[str, str]], possible: Mapping[tuple[str, str], int]
) -> tuple[
    dict[tuple[str, int], set[Decimal]], dict[tuple[str, int], list[SourceRef]], dict[tuple[str, int], int | float]
]:
    times: dict[tuple[str, int], set[Decimal]] = {}
    rows: dict[tuple[str, int], list[SourceRef]] = {}
    values: dict[tuple[str, int], int | float] = {}
    for key in keys:
        page = pages[key]
        for row, value in page.rows.items():
            record_key = (key[0], row)
            values.setdefault(record_key, value)
            rows.setdefault(record_key, []).append(SourceRef(page=page.page, value=value))
            possible_time = times.setdefault(record_key, set())
            for unit in (_SECONDS, _MILLISECONDS):
                if possible[key] & (1 << _UNIT_BITS[unit]):
                    possible_time.add(_page_time(Decimal(str(value)), unit))
    for record in rows.values():
        record.sort(key=lambda source: (source.page, _canonical_value(source.value)))
    return times, rows, values


def _evaluate(
    pages: Mapping[tuple[str, str], _PageData], pins: Mapping[tuple[str, str, int], _Pin]
) -> _Evaluation | None:
    if not pages:
        return _Evaluation({}, {}, {}, {})

    keys = sorted(pages)
    domains = {key: _page_domain(pages[key]) for key in keys}
    if any(domain == 0 for domain in domains.values()) or not _apply_pins(pages, pins, domains):
        return None
    possible = _possible_units(pages, pins, keys, domains)
    if possible is None:
        return None
    times, rows, values = _collect_rows(pages, keys, possible)
    return _Evaluation(possible, times, rows, values)


class Ledger:
    """A receipt-backed warehouse for overlapping backfill pages.

    Each page has one unit. If the unit is omitted the page may be seconds or
    integer milliseconds. A row is committed only when every feasible unit
    assignment gives it the same instant; otherwise it is held as pending.

    Examples:
        ```py
        from pydantic_extra_types import epoch

        ledger = epoch.Ledger()
        ledger.add_page(epoch.Page(page='A', rows={10: -2, 11: -1, 12: 0}))
        ledger.add_page(epoch.Page(page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))
        assert [(c.row, c.time) for c in ledger.committed] == [(12, '0')]
        ```
    """

    def __init__(self) -> None:
        self._pages: dict[tuple[str, str], _PageData] = {}
        self._pins: dict[tuple[str, str, int], _Pin] = {}
        self._committed: dict[tuple[str, int], CommittedRecord] = {}
        self._pending: dict[tuple[str, int], PendingRecord] = {}
        self._retracted: dict[tuple[str, int], RetractedRecord] = {}
        self._seen: set[str] = set()

    @classmethod
    def load(cls, source: str | Path | Mapping[str, Any] | bytes) -> Ledger:
        """Load a receipt from a mapping, JSON string, bytes, or a file path."""
        ledger = cls()
        if isinstance(source, Path):
            data = json.loads(source.read_text())
        elif isinstance(source, str):
            text = source.lstrip()
            if text.startswith(('{', '[')):
                data = json.loads(source)
            else:
                data = json.loads(Path(source).read_text())
        elif isinstance(source, bytes):
            data = json.loads(source)
        else:
            data = source
        if not isinstance(data, Mapping):
            raise ValueError('receipt must be a mapping')
        return ledger._restore(data)

    @classmethod
    def from_receipt(cls, source: str | Path | Mapping[str, Any] | bytes) -> Ledger:
        """Alias for [`Ledger.load`][pydantic_extra_types.epoch.Ledger.load]."""
        return cls.load(source)

    def save(self, target: str | Path | None = None) -> dict[str, Any] | None:
        """Write the JSON receipt to `target`, or return it when no target is given."""
        receipt = self.receipt()
        if target is None:
            return receipt
        Path(target).write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
        return None

    def receipt(self) -> dict[str, Any]:
        """Return the complete JSON-serialisable warehouse receipt."""
        pages = [
            PageState(
                device=key[0],
                page=key[1],
                unit=Unit(page.unit) if page.unit else None,
                resolved_unit=Unit(unit_name) if (unit_name := _single_unit(self._resolved_unit(key))) else None,
                revision=page.revision,
                rows=[Row(row=row, value=value) for row, value in sorted(page.rows.items())],
            ).model_dump(mode='json')
            for key, page in sorted(self._pages.items())
        ]
        return {
            'version': 1,
            'window_seconds': ['-3', '3'],
            'pages': pages,
            'calibrations': [
                {
                    'device': pin.device,
                    'page': pin.page,
                    'row': pin.row,
                    'time': _decimal_str(pin.time),
                }
                for pin in sorted(self._pins.values(), key=lambda item: (item.device, item.page, item.row))
            ],
            'committed': [record.model_dump(mode='json') for record in self._sorted_records(self._committed)],
            'pending': [record.model_dump(mode='json') for record in self._sorted_records(self._pending)],
            'retracted': [record.model_dump(mode='json') for record in self._sorted_records(self._retracted)],
            'processed': sorted(self._seen),
        }

    @property
    def committed(self) -> list[CommittedRecord]:
        return self._sorted_records(self._committed)

    @property
    def pending(self) -> list[PendingRecord]:
        return self._sorted_records(self._pending)

    @property
    def retracted(self) -> list[RetractedRecord]:
        return self._sorted_records(self._retracted)

    @property
    def records(self) -> list[CommittedRecord]:
        """Alias for [`committed`][pydantic_extra_types.epoch.Ledger.committed]."""
        return self.committed

    @property
    def pages(self) -> list[PageState]:
        return [PageState.model_validate(page) for page in self.receipt()['pages']]

    def lookup(self, device: str, page: str, row: int) -> SourceRef | None:
        """Return the original value reported for `row` on `device`/`page`."""
        data = self._pages.get((str(device), str(page)))
        if data is None or row not in data.rows:
            return None
        return SourceRef(page=str(page), value=data.rows[row])

    def raw_value(self, device: str, page: str, row: int) -> int | float | None:
        source = self.lookup(device, page, row)
        return None if source is None else source.value

    def receipt_entry(self, device: str, page: str, row: int) -> SourceRef | None:
        """Return the receipt entry for one device, page and row."""
        return self.lookup(device, page, row)

    def reported(self, device: str, page: str, row: int) -> int | float | None:
        """Alias for [`raw_value`][pydantic_extra_types.epoch.Ledger.raw_value]."""
        return self.raw_value(device, page, row)

    def confirmed_time(self, device: str, row: int) -> str | None:
        record = self._committed.get((str(device), row))
        return None if record is None else record.time

    def get_record(self, device: str, row: int) -> CommittedRecord | None:
        return self._committed.get((str(device), row))

    def receive(self, item: Any, *, strict: bool = False) -> ReceiveResult:
        """Receive one page, calibration, correction or their mapping form."""
        if isinstance(item, (Page, Calibration, Correction)):
            value: Any = item
        elif isinstance(item, Mapping):
            value = self._coerce_mapping(item)
        elif (
            isinstance(item, (list, tuple))
            and item
            and all(isinstance(entry, (Page, Calibration, Correction)) for entry in item)
        ):
            results = [self.receive(entry, strict=strict) for entry in item]
            changes = [change for result in results for change in result.changes]
            conflicts = [conflict for result in results for conflict in result.conflicts]
            return self._result('batch', results[-1].status if results else 'empty', changes, conflicts)
        else:
            raise TypeError(f'unsupported ledger input: {type(item).__name__}')
        if isinstance(value, Page):
            return self.add_page(value, strict=strict)
        if isinstance(value, Calibration):
            return self.calibrate(value, strict=strict)
        if isinstance(value, Correction):
            return self.correct(value, strict=strict)
        raise TypeError(f'unsupported ledger input: {type(value).__name__}')

    def receive_page(self, item: Any, *, strict: bool = False) -> ReceiveResult:
        return self.add_page(item, strict=strict)

    def receive_calibration(self, item: Any, *, strict: bool = False) -> ReceiveResult:
        return self.calibrate(item, strict=strict)

    def receive_correction(self, item: Any, *, strict: bool = False) -> ReceiveResult:
        return self.correct(item, strict=strict)

    def add_page(
        self,
        page: Page | Mapping[str, Any] | str | int | None = None,
        *,
        device: str | None = None,
        rows: Mapping[int, int | float] | Iterable[tuple[int, int | float]] | None = None,
        unit: Unit | str | None = None,
        strict: bool = False,
    ) -> ReceiveResult:
        """Receive a page, replacing any earlier page with the same device and page number."""
        if not isinstance(page, Page):
            if isinstance(page, Mapping):
                page = Page.model_validate(page)
            else:
                page = Page(page=page, device=device, rows=rows or {}, unit=_unit(unit))
        return self._apply_page(page, strict=strict)

    def calibrate(
        self,
        calibration: Calibration | Mapping[str, Any] | None = None,
        *,
        device: str | None = None,
        page: str | int | None = None,
        row: int | None = None,
        time: Any = None,
        strict: bool = False,
    ) -> ReceiveResult:
        """Receive a calibration pinning one page row to an absolute second."""
        if not isinstance(calibration, Calibration):
            if isinstance(calibration, Mapping):
                calibration = Calibration.model_validate(calibration)
            else:
                calibration = Calibration(device=device, page=page, row=row, time=time)
        return self._apply_calibration(calibration, strict=strict)

    def correct(
        self, correction: Correction | Mapping[str, Any] | None = None, *, strict: bool = False
    ) -> ReceiveResult:
        """Atomically withdraw and apply calibrations, reporting only the net change."""
        if not isinstance(correction, Correction):
            correction = Correction.model_validate(correction)
        return self._apply_correction(correction, strict=strict)

    def submit(self, item: Any, *, strict: bool = True) -> ReceiveResult:
        """Receive an input and raise [`EpochConflict`][pydantic_extra_types.epoch.EpochConflict] on refusal."""
        return self.receive(item, strict=strict)

    def _coerce_mapping(self, item: Mapping[str, Any]) -> Page | Calibration | Correction:
        if 'withdraw' in item or 'withdraws' in item or 'apply' in item or 'adopt' in item:
            return Correction.model_validate(item)
        if 'rows' in item or 'values' in item or 'entries' in item or 'lines' in item or 'samples' in item:
            return Page.model_validate(item)
        return Calibration.model_validate(item)

    def _resolved_unit(self, key: tuple[str, str]) -> int | None:
        evaluation = _evaluate(self._pages, self._pins)
        if evaluation is None:
            return None
        return evaluation.units.get(key)

    def _apply_page(self, page: Page, *, strict: bool) -> ReceiveResult:
        key = _page_key(page.device, page.page)
        existing = self._pages.get(key)
        if (
            existing is not None
            and existing.unit == (page.unit.value if page.unit else None)
            and existing.rows == page.row_values()
        ):
            return self._duplicate('page', strict=strict)
        canonical = {
            'kind': 'page',
            'device': key[0],
            'page': key[1],
            'unit': page.unit.value if page.unit is not None else None,
            'rows': [[row, _canonical_value(value)] for row, value in sorted(page.row_values().items())],
        }
        digest = self._digest(canonical)

        rows = page.row_values()
        revision = self._pages[key].revision + 1 if key in self._pages else 1
        candidate = _PageData(
            device=key[0], page=key[1], rows=rows, unit=page.unit.value if page.unit else None, revision=revision
        )
        pages = dict(self._pages)
        pages[key] = candidate
        evaluation = _evaluate(pages, self._pins)
        if evaluation is None:
            return self._conflict(
                Conflict(
                    kind='page',
                    device=key[0],
                    page=key[1],
                    message=f'page {key[1]!r} for device {key[0]!r} has no consistent unit interpretation',
                ),
                strict=strict,
            )

        self._pages = pages
        self._seen.add(digest)
        return self._recommit('page', evaluation, strict=strict)

    def _apply_calibration(self, calibration: Calibration, *, strict: bool) -> ReceiveResult:
        exact = self._exact_pin(calibration)
        if exact is not None and exact.time == calibration.seconds:
            return self._duplicate('calibration', strict=strict)
        resolved = self._resolve_calibration(calibration)
        if isinstance(resolved, Conflict):
            return self._conflict(resolved, strict=strict)
        device, page, row, time = resolved
        canonical = {
            'kind': 'calibration',
            'device': device,
            'page': page,
            'row': row,
            'time': _decimal_str(time),
        }
        if (device, page, row) in self._pins and self._pins[(device, page, row)].time == time:
            return self._duplicate('calibration', strict=strict)
        digest = self._digest(canonical)
        if not _in_window(time):
            return self._conflict(
                Conflict(
                    kind='calibration',
                    device=device,
                    page=page,
                    row=row,
                    message=f'calibration time {_decimal_str(time)} is outside the backfill window',
                ),
                strict=strict,
            )

        pins = dict(self._pins)
        pins[(device, page, row)] = _Pin(device, page, row, time)
        evaluation = _evaluate(self._pages, pins)
        if evaluation is None:
            return self._conflict(
                Conflict(
                    kind='calibration',
                    device=device,
                    page=page,
                    row=row,
                    message=(
                        f'calibration for device {device!r} page {page!r} row {row} '
                        f'at {_decimal_str(time)} conflicts with the existing pages'
                    ),
                ),
                strict=strict,
            )

        self._pins = pins
        self._seen.add(digest)
        return self._recommit('calibration', evaluation, strict=strict)

    def _apply_correction(self, correction: Correction, *, strict: bool) -> ReceiveResult:
        device = correction.device
        withdraw: list[tuple[str, str, int, Decimal | None]] = []
        for item in correction.withdraw:
            resolved = self._resolve_calibration(item, device=device, require_existing=False)
            if isinstance(resolved, Conflict):
                return self._conflict(resolved, strict=strict)
            item_device, item_page, item_row, resolved_time = resolved
            withdraw_time: Decimal | None = resolved_time
            if item.seconds is None:
                existing = self._pins.get((item_device, item_page, item_row))
                withdraw_time = None if existing is None else existing.time
            withdraw.append((item_device, item_page, item_row, withdraw_time))
        apply: list[tuple[str, str, int, Decimal]] = []
        for item in correction.apply:
            resolved = self._resolve_calibration(item, device=device)
            if isinstance(resolved, Conflict):
                return self._conflict(resolved, strict=strict)
            apply.append(resolved)

        canonical = {
            'kind': 'correction',
            'device': _device_name(device),
            'withdraw': sorted(
                [
                    [item[0], item[1], item[2], _decimal_str(item[3]) if item[3] is not None else None]
                    for item in withdraw
                ]
            ),
            'apply': sorted([[item[0], item[1], item[2], _decimal_str(item[3])] for item in apply]),
        }
        already = all((item[0], item[1], item[2]) not in self._pins for item in withdraw) and all(
            (
                self._pins.get((item[0], item[1], item[2])) is not None
                and self._pins[(item[0], item[1], item[2])].time == item[3]
            )
            for item in apply
        )
        if already:
            return self._duplicate('correction', strict=strict)
        digest = self._digest(canonical)

        pins = dict(self._pins)
        for item_device, item_page, item_row, withdraw_time in withdraw:
            key = (item_device, item_page, item_row)
            existing = pins.get(key)
            if existing is None:
                return self._conflict(
                    Conflict(
                        kind='correction',
                        device=item_device,
                        page=item_page,
                        row=item_row,
                        message=f'no calibration to withdraw for device {item_device!r} page {item_page!r} row {item_row}',
                    ),
                    strict=strict,
                )
            if withdraw_time is not None and existing.time != withdraw_time:
                return self._conflict(
                    Conflict(
                        kind='correction',
                        device=item_device,
                        page=item_page,
                        row=item_row,
                        message=(
                            f'calibration to withdraw for device {item_device!r} page {item_page!r} '
                            f'row {item_row} has time {_decimal_str(existing.time)}, not {_decimal_str(withdraw_time)}'
                        ),
                    ),
                    strict=strict,
                )
            del pins[key]
        for item_device, item_page, item_row, item_time in apply:
            if not _in_window(item_time):
                return self._conflict(
                    Conflict(
                        kind='correction',
                        device=item_device,
                        page=item_page,
                        row=item_row,
                        message=f'calibration time {_decimal_str(item_time)} is outside the backfill window',
                    ),
                    strict=strict,
                )
            pins[(item_device, item_page, item_row)] = _Pin(item_device, item_page, item_row, item_time)

        evaluation = _evaluate(self._pages, pins)
        if evaluation is None:
            return self._conflict(
                Conflict(kind='correction', device=device, message='correction conflicts with the existing pages'),
                strict=strict,
            )

        self._pins = pins
        self._seen.add(digest)
        return self._recommit('correction', evaluation, strict=strict)

    def _resolve_calibration(
        self, calibration: Calibration, *, device: str | None = None, require_existing: bool = True
    ) -> tuple[str, str, int, Decimal] | Conflict:
        requested_device = device if device is not None else calibration.device
        page = calibration.page
        candidate_keys = [
            key
            for key in self._pages
            if key[1] == page and (requested_device is None or key[0] == _device_name(requested_device))
        ]
        if not candidate_keys:
            return Conflict(
                kind='calibration',
                device=_device_name(requested_device),
                page=page,
                row=calibration.row,
                message=f'unknown page {page!r} for device {requested_device!r}',
            )
        if len(candidate_keys) > 1:
            return Conflict(
                kind='calibration',
                device=requested_device,
                page=page,
                row=calibration.row,
                message=f'page {page!r} exists for more than one device; a device is required',
            )
        resolved_device, resolved_page = candidate_keys[0]
        if calibration.row not in self._pages[(resolved_device, resolved_page)].rows:
            return Conflict(
                kind='calibration',
                device=resolved_device,
                page=resolved_page,
                row=calibration.row,
                message=f'row {calibration.row} is not present on device {resolved_device!r} page {resolved_page!r}',
            )
        if calibration.seconds is None:
            existing = self._pins.get((resolved_device, resolved_page, calibration.row))
            if existing is not None:
                return existing.device, existing.page, existing.row, existing.time
            return Conflict(
                kind='calibration',
                device=resolved_device,
                page=resolved_page,
                row=calibration.row,
                message='calibration time is required',
            )
        return resolved_device, resolved_page, calibration.row, calibration.seconds

    def _exact_pin(self, calibration: Calibration) -> _Pin | None:
        if calibration.seconds is None or calibration.device is None:
            return None
        return self._pins.get((calibration.device, calibration.page, calibration.row))

    def _recommit(self, kind: str, evaluation: _Evaluation, *, strict: bool) -> ReceiveResult:
        committed: dict[tuple[str, int], CommittedRecord] = {}
        pending: dict[tuple[str, int], PendingRecord] = {}
        for key, times in evaluation.times.items():
            sources = evaluation.rows.get(key, [])
            value = evaluation.values[key]
            if len(times) == 1:
                time = next(iter(times))
                committed[key] = CommittedRecord(
                    device=key[0],
                    row=key[1],
                    time=_decimal_str(time),
                    bucket=_bucket(time),
                    value=value,
                    sources=sources,
                )
            else:
                ordered = sorted(times)
                pending[key] = PendingRecord(
                    device=key[0],
                    row=key[1],
                    times=[_decimal_str(time) for time in ordered],
                    buckets=[_bucket(time) for time in ordered],
                    value=value,
                    sources=sources,
                )

        changes: list[Change] = []
        for key in sorted(set(self._committed) | set(committed)):
            previous = self._committed.get(key)
            current = committed.get(key)
            if previous is not None and current is not None:
                if previous.time == current.time and previous.bucket == current.bucket:
                    continue
                changes.append(
                    Change(
                        op='correct',
                        device=key[0],
                        row=key[1],
                        time=current.time,
                        bucket=current.bucket,
                        previous_time=previous.time,
                        previous_bucket=previous.bucket,
                        value=current.value,
                        sources=current.sources,
                    )
                )
                self._retracted.pop(key, None)
            elif previous is not None:
                held = pending.get(key)
                reason = 'ambiguous' if held is not None else 'removed'
                changes.append(
                    Change(
                        op='retract',
                        device=key[0],
                        row=key[1],
                        previous_time=previous.time,
                        previous_bucket=previous.bucket,
                        reason=reason,
                        value=previous.value,
                        sources=previous.sources,
                    )
                )
                self._retracted[key] = RetractedRecord(
                    device=key[0],
                    row=key[1],
                    reason=reason,
                    time=previous.time,
                    bucket=previous.bucket,
                    sources=previous.sources,
                )
            elif current is not None:
                changes.append(
                    Change(
                        op='commit',
                        device=key[0],
                        row=key[1],
                        time=current.time,
                        bucket=current.bucket,
                        value=current.value,
                        sources=current.sources,
                    )
                )
                self._retracted.pop(key, None)

        self._committed = committed
        self._pending = pending
        return self._result(kind, 'applied', changes, [], strict=strict)

    def _result(
        self,
        kind: str,
        status: str,
        changes: Sequence[Change],
        conflicts: Sequence[Conflict],
        *,
        strict: bool = False,
    ) -> ReceiveResult:
        result = ReceiveResult(
            kind=kind,
            status=status,
            changes=list(changes),
            conflicts=list(conflicts),
            pending=self.pending,
            committed=self.committed,
            retracted=self.retracted,
        )
        if strict and result.conflicts:
            raise EpochConflict(result.conflicts)
        return result

    def _conflict(self, conflict: Conflict, *, strict: bool) -> ReceiveResult:
        return self._result(conflict.kind, 'conflict', [], [conflict], strict=strict)

    def _duplicate(self, kind: str, *, strict: bool) -> ReceiveResult:
        return self._result(kind, 'duplicate', [], [], strict=strict)

    def _restore(self, data: Mapping[str, Any]) -> Ledger:
        for page_data in data.get('pages', []):
            page = PageState.model_validate(page_data)
            key = (page.device, page.page)
            raw_unit = page.unit.value if page.unit is not None else None
            self._pages[key] = _PageData(
                device=key[0],
                page=key[1],
                rows={row.row: row.value for row in page.rows},
                unit=raw_unit,
                revision=page.revision,
            )
        for calibration_data in data.get('calibrations', []):
            calibration = Calibration.model_validate(calibration_data)
            assert calibration.seconds is not None
            calibration_key = (calibration.device or '', calibration.page, calibration.row)
            self._pins[calibration_key] = _Pin(
                calibration_key[0], calibration_key[1], calibration_key[2], calibration.seconds
            )
        self._committed = {
            (record.device, record.row): record
            for record in (CommittedRecord.model_validate(item) for item in data.get('committed', []))
        }
        self._retracted = {
            (record.device, record.row): record
            for record in (RetractedRecord.model_validate(item) for item in data.get('retracted', []))
        }
        self._seen = {str(item) for item in data.get('processed', [])}
        evaluation = _evaluate(self._pages, self._pins)
        if evaluation is not None:
            self._pending = {
                key: PendingRecord(
                    device=key[0],
                    row=key[1],
                    times=[_decimal_str(time) for time in sorted(times)],
                    buckets=[_bucket(time) for time in sorted(times)],
                    value=evaluation.values[key],
                    sources=evaluation.rows.get(key, []),
                )
                for key, times in evaluation.times.items()
                if len(times) > 1
            }
        return self

    @staticmethod
    def _digest(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    @staticmethod
    def _sorted_records(records: Mapping[tuple[str, int], Any]) -> list[Any]:
        return [records[key] for key in sorted(records)]


BackfillLedger = Ledger
Warehouse = Ledger
Reconciler = Ledger
ReconciliationLedger = Ledger
