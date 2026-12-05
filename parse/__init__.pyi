import re
from typing import Any, Callable, Generic, Literal, Protocol, TypeVar, overload


__all__ = [
    'parse', 'search', 'findall', 'compile', 'with_pattern',
    'Parser', 'Result', 'Match', 'ResultIterator',
    'AppendOnlyArchive', 'Archive', 'ScanArchive', 'SharedArchive',
    'SearchWindow', 'Window', 'ReadWindow', 'WindowReader',
    'ScreenedMatch', 'FieldMatch', 'ScanMatch',
    'ConversionMemo', 'ConversionCache', 'ConversionOutcome', 'Stamp',
    'shared_read', 'open_archive', 'scan_archive',
]

_T = TypeVar('_T')
_T_co = TypeVar('_T_co', covariant=True)

class _TypeConverter(Protocol[_T_co]):
	def __call__(self, string: str) -> _T_co: ...


_TTypeConverter = TypeVar('_TTypeConverter', bound='_TypeConverter[Any]')


def with_pattern(pattern: str, regex_group_count=None) -> Callable[[_TTypeConverter], _TTypeConverter]: ...


class Result:
	fixed: tuple[Any, ...]
	named: dict[str, Any]
	spans: dict[int|str, tuple[int, int]]

	def __init__(self, fixed: tuple[Any, ...], named: dict[str, Any], spans: dict[int|str, tuple[int, int]]) -> None: ...
	def __getitem__(self, item) -> Any: ...
	def __contains__(self, name) -> bool: ...


class Match:
	parser: "Parser"
	match: re.Match # type: ignore[type-arg]

	def __init__(self, parser: "Parser", match: re.Match) -> None: ... # type: ignore[type-arg]
	def evaluate_result(self) -> Result: ...


class ResultIterator(Generic[_T]):
	parser: "Parser"
	string: str
	pos: int
	endpos: int
	evaluate_result: bool
	def __next__(self) -> _T: ...
	next = __next__

	def __init__(self, parser: "Parser", string: str, pos: int, endpos: int | None, evaluate_result: bool = True) -> None: ...
	def __iter__(self) -> "ResultIterator[_T]": ...


class TooManyFields(ValueError): ...
class RepeatedNameError(ValueError): ...


class Parser:
	def __init__(self, format: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, case_sensitive: bool = False) -> None: ...

	@property
	def named_fields(self) -> list[str]: ...

	@property
	def fixed_fields(self) -> list[int]: ...

	@property
	def format(self) -> str: ...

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

	def archive(self, text: str = "", radius: int | None = None, bounded: int | None = None) -> "AppendOnlyArchive": ...


@overload
def parse(format: str, string: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True, case_sensitive: bool = ...) -> Result | None: ...
@overload
def parse(format: str, string: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False], case_sensitive: bool = ...) -> Match | None: ...
@overload
def parse(format: str, string: str, extra_types, evaluate_result: Literal[False], case_sensitive: bool = ...) -> Match | None: ...


@overload
def search(format: str, string: str, pos: int = 0, endpos: int | None = None, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True, case_sensitive: bool = False) -> Result | None: ...
@overload
def search(format: str, string: str, pos: int = 0, endpos: int | None = None, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False], case_sensitive: bool = False) -> Match | None: ...
@overload
def search(format: str, string: str, pos: int, endpos: int | None, extra_types, evaluate_result: Literal[False], case_sensitive: bool = False) -> Match | None: ...


@overload
def findall(format: str, string: str, pos: int = 0, endpos=None, extra_types: dict[str, _TypeConverter[Any]] | None = None, evaluate_result: Literal[True] = True, case_sensitive: bool = False) -> ResultIterator[Result]: ...
@overload
def findall(format: str, string: str, pos: int = 0, endpos=None, extra_types: dict[str, _TypeConverter[Any]] | None = None, *, evaluate_result: Literal[False], case_sensitive: bool = False) -> ResultIterator[Match]: ...
@overload
def findall(format, string, pos, endpos, extra_types, evaluate_result: Literal[False], case_sensitive: bool = False) -> ResultIterator[Match]: ...


def compile(format: str, extra_types: dict[str, _TypeConverter[Any]] | None = None, case_sensitive: bool = False) -> Parser: ...


class Stamp:
	index: int
	start: int
	end: int
	chunk: str
	def __init__(self, index: int, start: int, end: int, chunk: str) -> None: ...


class ConversionOutcome:
	ok: bool
	value: Any
	error: BaseException | None
	def __init__(self, ok: bool, value: Any = ..., error: BaseException | None = ...) -> None: ...
	def raise_if_failed(self) -> Any: ...


class ConversionMemo:
	invocations: int
	hits: int
	def __init__(self) -> None: ...
	def make_key(self, parser: Parser, group: Any, span: tuple[int, int], text: str) -> tuple[Any, ...]: ...
	def convert(self, parser: Parser, match: re.Match, group: Any, span: tuple[int, int], text: str) -> Any: ... # type: ignore[type-arg]
	def outcome(self, parser: Parser, match: re.Match, group: Any, span: tuple[int, int], text: str) -> ConversionOutcome: ... # type: ignore[type-arg]
	def __len__(self) -> int: ...


class ScreenedMatch:
	archive: "AppendOnlyArchive"
	parser: Parser
	match: re.Match # type: ignore[type-arg]
	def __init__(self, archive: "AppendOnlyArchive", parser: Parser, match: re.Match) -> None: ... # type: ignore[type-arg]
	def span(self, group: Any = 0) -> tuple[int, int]: ...
	def start(self, group: Any = 0) -> int: ...
	def end(self, group: Any = 0) -> int: ...
	def group(self, *groups: Any) -> Any: ...
	def groups(self, default: Any = None) -> tuple[Any, ...]: ...
	def groupdict(self, default: Any = None) -> dict[str, Any]: ...
	@property
	def span_tuple(self) -> tuple[int, int]: ...
	@property
	def match_start(self) -> int: ...
	@property
	def match_end(self) -> int: ...
	def evaluate_result(self) -> Result: ...
	def review(self) -> Result: ...
	def review_outcome(self) -> ConversionOutcome: ...


class SearchWindow(Generic[_T]):
	archive: "AppendOnlyArchive"
	parser: Parser
	end: int
	radius: int | None
	pos: int
	def __init__(self, archive: "AppendOnlyArchive", parser: Parser, end: int, radius: int | None = None) -> None: ...
	def __iter__(self) -> "SearchWindow[ScreenedMatch]": ...
	def __next__(self) -> ScreenedMatch: ...
	next = __next__
	def screen(self) -> list[ScreenedMatch]: ...
	def all(self) -> list[ScreenedMatch]: ...
	def spans(self, group: Any = 0) -> list[tuple[int, int]]: ...
	def review_all(self) -> list[Result]: ...


Window = SearchWindow
ReadWindow = SearchWindow
WindowReader = SearchWindow


class AppendOnlyArchive:
	text: str
	parser: Parser
	memo: ConversionMemo
	stamps: list[Stamp]
	radius: int | None
	stats: dict[str, int]
	def __init__(
		self,
		text: str | Parser = "",
		parser: Parser | None = None,
		format: str | None = None,
		extra_types: dict[str, _TypeConverter[Any]] | None = None,
		case_sensitive: bool = False,
		radius: int | None = None,
		bounded: int | None = None,
		context: int | None = None,
	) -> None: ...
	@property
	def length(self) -> int: ...
	@property
	def frontier(self) -> int: ...
	def __len__(self) -> int: ...
	def append(self, chunk: str) -> Stamp: ...
	def stamp(self, chunk: str = "") -> Stamp: ...
	def write(self, chunk: str) -> Stamp: ...
	def window(self, end: int | None = None, *, radius: int | None = None, bounded: int | None = None) -> SearchWindow: ...
	def open_window(self, end: int | None = None, *, radius: int | None = None, bounded: int | None = None) -> SearchWindow: ...
	def review(self, screened: ScreenedMatch) -> Result: ...
	def review_outcome(self, screened: ScreenedMatch) -> ConversionOutcome: ...


Archive = AppendOnlyArchive
ScanArchive = AppendOnlyArchive
SharedArchive = AppendOnlyArchive
FieldMatch = ScreenedMatch
ScanMatch = ScreenedMatch
ConversionCache = ConversionMemo


def shared_read(
	format: str,
	text: str = "",
	extra_types: dict[str, _TypeConverter[Any]] | None = None,
	case_sensitive: bool = False,
	*,
	radius: int | None = None,
	bounded: int | None = None,
	context: int | None = None,
) -> AppendOnlyArchive: ...


open_archive = shared_read
scan_archive = shared_read
