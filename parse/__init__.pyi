import re
from collections import namedtuple
from typing import Any, Callable, Generic, Literal, Protocol, TypeVar, overload


__all__ = [
    'parse', 'search', 'findall', 'with_pattern',
    'Occurrence', 'Candidate', 'RepeatConflict', 'ParseError',
    'RepeatMismatch', 'ConversionError', 'RepeatStrategy',
    'normalize_repeat_strategy',
]

_T = TypeVar('_T')
_T_co = TypeVar('_T_co', covariant=True)

class _TypeConverter(Protocol[_T_co]):
    def __call__(self, string: str) -> _T_co: ...


_TTypeConverter = TypeVar('_TTypeConverter', bound='_TypeConverter[Any]')


def with_pattern(pattern: str, regex_group_count=None) -> Callable[[_TTypeConverter], _TTypeConverter]: ...

def normalize_repeat_strategy(strategy: str | None) -> str | None: ...


class RepeatStrategy:
    VALUE: str
    TEXT: str
    INT: str
    INTEGER: str
    NUMERIC: str
    RAW: str
    CHARS: str
    CHARACTERS: str
    CODE: str
    EXACT: str


class ParseError(ValueError): ...
class ConversionError(ParseError):
    field: str | None
    raw: str | None
    span: tuple[int, int] | None
    position: int | None
    cause: BaseException | None
    occurrence: "Occurrence | None"
    def __init__(self, message: str | None = ..., field: str | None = ..., raw: str | None = ..., span: tuple[int, int] | None = ..., occurrence: "Occurrence | None" = ..., cause: BaseException | None = ...) -> None: ...
class ParseConversionError(ConversionError): ...
class TypeConversionError(ConversionError): ...


OccurrenceBase = namedtuple('OccurrenceBase', ['name', 'value', 'raw', 'span', 'ordinal'])
class Occurrence(OccurrenceBase):  # type: ignore[misc]
    name: Any
    value: Any
    raw: str
    span: tuple[int, int]
    ordinal: int
    @property
    def start(self) -> int: ...
    @property
    def end(self) -> int: ...


class RepeatConflict:
    name: str
    strategy: str
    occurrences: tuple[Occurrence, ...]
    @property
    def raw_texts(self) -> tuple[str, ...]: ...
    @property
    def spans(self) -> tuple[tuple[int, int], ...]: ...
    @property
    def values(self) -> tuple[Any, ...]: ...
    def __init__(self, name: str, strategy: str, occurrences: tuple[Occurrence, ...]) -> None: ...


class Candidate:
    index: int
    occurrences: tuple[Occurrence, ...]
    conflicts: tuple[RepeatConflict, ...]
    conversion_error: ConversionError | None
    result: "Result | None"
    @property
    def ok(self) -> bool: ...
    def occurrences_of(self, name: str) -> tuple[Occurrence, ...]: ...
    def named_occurrences(self) -> dict[str, tuple[Occurrence, ...]]: ...
    def __init__(self, index: int, occurrences: tuple[Occurrence, ...], conflicts: tuple[RepeatConflict, ...] = ..., conversion_error: ConversionError | None = ..., result: "Result | None" = ...) -> None: ...


class RepeatMismatch(ParseError):
    strategy: str
    candidates: tuple[Candidate, ...]
    first_candidate: Candidate | None
    conflicts: tuple[RepeatConflict, ...]
    conversion_errors: tuple[ConversionError, ...]
    @property
    def occurrences(self) -> tuple[Occurrence, ...]: ...
    @property
    def raw_texts(self) -> tuple[str, ...]: ...
    @property
    def spans(self) -> tuple[tuple[int, int], ...]: ...
    def __init__(self, strategy: str, candidates: tuple[Candidate, ...], message: str | None = ...) -> None: ...
class RepeatCheckError(RepeatMismatch): ...
class RepeatedValueMismatch(RepeatMismatch): ...


class Result:
    fixed: tuple[Any, ...]
    named: dict[str, Any]
    spans: dict[int|str, tuple[int, int] | list[tuple[int, int]]]
    occurrences: tuple[Occurrence, ...]
    @property
    def occurrences_by_name(self) -> dict[str, tuple[Occurrence, ...]]: ...
    @property
    def raw_texts(self) -> dict[str, tuple[str, ...]]: ...
    def occurrences_of(self, name: str) -> tuple[Occurrence, ...]: ...
    def __init__(self, fixed: tuple[Any, ...], named: dict[str, Any], spans: dict[int|str, tuple[int, int]], occurrences: tuple[Occurrence, ...] = ()) -> None: ...
    def __getitem__(self, item) -> Any: ...
    def __contains__(self, name: str) -> bool: ...


class Match:
    parser: "Parser"
    match: re.Match # type: ignore[type-arg]

    def __init__(self, parser: "Parser", match: re.Match) -> None: ... # type: ignore[type-arg]
    def evaluate_result(self) -> Result: ...


class ResultIterator(Generic[_T]):
    parser: "Parser"
    string: str
    pos: int
    endpos: int | None
    evaluate_result: bool
    def __next__(self) -> _T: ...
    next = __next__

    def __init__(self, parser: "Parser", string: str, pos: int, endpos: int | None, evaluate_result: bool = True) -> None: ...
    def __iter__(self) -> "ResultIterator[_T]": ...


class StrategyResultIterator(Generic[_T]):
    parser: "Parser"
    string: str
    pos: int
    endpos: int | None
    evaluate_result: bool
    def __next__(self) -> _T: ...
    next = __next__
    def __init__(self, parser: "Parser", string: str, pos: int, endpos: int | None, evaluate_result: bool = True) -> None: ...
    def __iter__(self) -> "StrategyResultIterator[_T]": ...


class TooManyFields(ValueError): ...
class RepeatedNameError(ValueError): ...


class Parser:
    def __init__(self, format: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, case_sensitive: bool = False, repeat_strategy: str | None = None, repeat: str | None = None, **repeat_kwargs: Any) -> None: ...

    @property
    def named_fields(self) -> list[str]: ...

    @property
    def fixed_fields(self) -> list[int]: ...

    @property
    def format(self) -> str: ...

    @property
    def repeat_strategy(self) -> str | None: ...

    @overload
    def parse(self, string: str, evaluate_result: Literal[True] = True) -> Result | None: ...
    @overload
    def parse(self, string: str, *, evaluate_result: Literal[False]) -> Match | None: ...
    @overload
    def parse(self, string: str, evaluate_result: Literal[False]) -> Match | None: ...

    @overload
    def search(self, string: str, pos: int = 0, endpos: int | None = None, evaluate_result: Literal[True] = True) -> Result | None: ...
    @overload
    def search(self, string: str, pos: int = 0, endpos: int | None = None, *, evaluate_result: Literal[False]) -> Match | None: ...
    @overload
    def search(self, string: str, pos: int, endpos: int | None, evaluate_result: Literal[False]) -> Match | None: ...

    @overload
    def findall(self, string: str, pos: int = 0, endpos=None, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True) -> ResultIterator[Result]: ...
    @overload
    def findall(self, string: str, pos: int = 0, endpos=None, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False]) -> ResultIterator[Match]: ...
    @overload
    def findall(self, string: str, pos: int, endpos: int | None, extra_types, evaluate_result: Literal[False]) -> ResultIterator[Match]: ...

    def evaluate_result(self, m: re.Match) -> Result: ... # type: ignore[type-arg]


@overload
def parse(format: str, string: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True, case_sensitive: bool = ..., repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> Result | None: ...
@overload
def parse(format: str, string: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False], case_sensitive: bool = ..., repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> Match | None: ...
@overload
def parse(format: str, string: str, extra_types, evaluate_result: Literal[False], case_sensitive: bool = ..., repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> Match | None: ...


@overload
def search(format: str, string: str, pos: int = 0, endpos: int | None = None, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True, case_sensitive: bool = False, repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> Result | None: ...
@overload
def search(format: str, string: str, pos: int = 0, endpos: int | None = None, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False], case_sensitive: bool = False, repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> Match | None: ...
@overload
def search(format: str, string: str, pos: int, endpos: int | None, extra_types, evaluate_result: Literal[False], case_sensitive: bool = False, repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> Match | None: ...


@overload
def findall(format: str, string: str, pos: int = 0, endpos=None, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True, case_sensitive: bool = False, repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> ResultIterator[Result]: ...
@overload
def findall(format: str, string: str, pos: int = 0, endpos=None, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False], case_sensitive: bool = False, repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> ResultIterator[Match]: ...
@overload
def findall(format: str, string: str, pos: int, endpos: int | None, extra_types, evaluate_result: Literal[False], case_sensitive: bool = False, repeat_strategy: str | None = ..., repeat: str | None = ..., **repeat_kwargs: Any) -> ResultIterator[Match]: ...


def compile(format: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, case_sensitive: bool = False, repeat_strategy: str | None = None, repeat: str | None = None, **repeat_kwargs: Any) -> Parser: ...
