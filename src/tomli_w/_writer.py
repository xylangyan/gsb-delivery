from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, time
from types import MappingProxyType

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Generator, Iterable
    from decimal import Decimal
    from typing import IO, Any, Final

ASCII_CTRL = frozenset(chr(i) for i in range(32)) | frozenset(chr(127))
ILLEGAL_BASIC_STR_CHARS = frozenset('"\\') | ASCII_CTRL - frozenset("\t")
BARE_KEY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz" "ABCDEFGHIJKLMNOPQRSTUVWXYZ" "0123456789" "-_"
)
ARRAY_TYPES = (list, tuple)
MAX_LINE_LENGTH = 100

COMPACT_ESCAPES = MappingProxyType(
    {
        "\u0008": "\\b",  # backspace
        "\u000a": "\\n",  # linefeed
        "\u000c": "\\f",  # form feed
        "\u000d": "\\r",  # carriage return
        "\u0022": '\\"',  # quote
        "\u005c": "\\\\",  # backslash
    }
)


class Path:
    """A location in the document, made up of mapping keys and array indices.

    Keys are matched verbatim, so a dot in a key name is part of the name and
    does not denote nesting. Integers are zero-based array positions.
    """

    __slots__ = ("parts",)

    def __init__(self, *parts: str | int):
        self.parts: Final[tuple[str | int, ...]] = parts

    def key(self, key: str) -> Path:
        return Path(*self.parts, key)

    def index(self, index: int) -> Path:
        return Path(*self.parts, index)

    def __repr__(self) -> str:
        return f"Path({', '.join(repr(part) for part in self.parts)})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Path):
            return NotImplemented
        return self.parts == other.parts

    def __hash__(self) -> int:
        return hash(self.parts)


class Context:
    def __init__(self, multiline_strings: bool | frozenset[Path], indent: int):
        if indent < 0:
            raise ValueError("Indent width must be non-negative")
        if isinstance(multiline_strings, bool):
            allow_multiline = multiline_strings
            multiline_string_paths: frozenset[Path] = frozenset()
        else:
            allow_multiline = False
            multiline_string_paths = multiline_strings
        self.allow_multiline: Final[bool] = allow_multiline
        self.multiline_string_paths: Final[frozenset[Path]] = multiline_string_paths
        # cache rendered inline tables (mapping from (object id, path) to
        # rendered inline table, so the same object at different locations can
        # follow the per-location multiline rules)
        self.inline_table_cache: Final[dict[tuple[int, Path], str]] = {}
        self.indent_str: Final = " " * indent


def dump(
    obj: Mapping[str, Any],
    fp: IO[bytes],
    /,
    *,
    multiline_strings: bool | Iterable[Path] = False,
    indent: int = 4,
) -> None:
    multiline_paths = _coerce_multiline_strings(multiline_strings)
    if not isinstance(multiline_paths, bool):
        _validate_multiline_string_paths(obj, multiline_paths)
    ctx = Context(multiline_paths, indent)
    for chunk in gen_table_chunks(obj, ctx, name="", path=Path()):
        fp.write(chunk.encode())


def dumps(
    obj: Mapping[str, Any],
    /,
    *,
    multiline_strings: bool | Iterable[Path] = False,
    indent: int = 4,
) -> str:
    multiline_paths = _coerce_multiline_strings(multiline_strings)
    if not isinstance(multiline_paths, bool):
        _validate_multiline_string_paths(obj, multiline_paths)
    ctx = Context(multiline_paths, indent)
    return "".join(gen_table_chunks(obj, ctx, name="", path=Path()))


def _coerce_multiline_strings(
    multiline_strings: bool | Iterable[Path],
) -> bool | frozenset[Path]:
    if isinstance(multiline_strings, bool):
        return multiline_strings
    if isinstance(multiline_strings, Path):
        raise TypeError(
            "multiline_strings expects a bool or an iterable of Path objects,"
            " wrap the Path in a list or tuple"
        )
    paths = tuple(multiline_strings)
    for path in paths:
        if not isinstance(path, Path):
            raise TypeError(
                "all multiline_strings locations must be Path instances,"
                f" got {path!r}"
            )
        for part in path.parts:
            if not isinstance(part, (str, int)) or isinstance(part, bool):
                raise TypeError(
                    "Path parts must be str keys or int array indices,"
                    f" got {part!r} in {path!r}"
                )
    return frozenset(paths)


def _validate_multiline_string_paths(
    obj: Mapping[str, Any], paths: frozenset[Path]
) -> None:
    for path in paths:
        current: Any = obj
        for part in path.parts:
            if isinstance(part, str):
                if not isinstance(current, Mapping) or part not in current:
                    raise ValueError(
                        f"multiline_strings location {path!r} does not point to"
                        f" a string: key {part!r} is not present"
                    )
                current = current[part]
            else:
                if not isinstance(current, ARRAY_TYPES):
                    raise ValueError(
                        f"multiline_strings location {path!r} does not point to"
                        f" a string: index {part} can only be used on an array"
                    )
                if not 0 <= part < len(current):
                    raise ValueError(
                        f"multiline_strings location {path!r} does not point to"
                        f" a string: array index {part} is out of range"
                    )
                current = current[part]
        if not isinstance(current, str):
            raise ValueError(
                f"multiline_strings location {path!r} does not point to a"
                f" string: got {type(current).__qualname__}"
            )


def gen_table_chunks(
    table: Mapping[str, Any],
    ctx: Context,
    *,
    name: str,
    path: Path,
    inside_aot: bool = False,
) -> Generator[str]:
    yielded = False
    literals: list[tuple[str, Any, Path]] = []
    tables: list[tuple[str, Any, bool, Path]] = []  # (key, value, inside_aot, path)
    for k, v in table.items():
        child_path = path.key(k)
        if isinstance(v, Mapping):
            tables.append((k, v, False, child_path))
        elif is_aot(v) and not all(
            is_suitable_inline_table(t, ctx, child_path.index(i))
            for i, t in enumerate(v)
        ):
            tables.extend(
                (k, t, True, child_path.index(i)) for i, t in enumerate(v)
            )
        else:
            literals.append((k, v, child_path))

    if inside_aot or name and (literals or not tables):
        yielded = True
        yield f"[[{name}]]\n" if inside_aot else f"[{name}]\n"

    if literals:
        yielded = True
        for k, v, value_path in literals:
            yield f"{format_key_part(k)} = {format_literal(v, ctx, value_path)}\n"

    for k, v, in_aot, value_path in tables:
        if yielded:
            yield "\n"
        else:
            yielded = True
        key_part = format_key_part(k)
        display_name = f"{name}.{key_part}" if name else key_part
        yield from gen_table_chunks(
            v, ctx, name=display_name, path=value_path, inside_aot=in_aot
        )


def format_literal(
    obj: object, ctx: Context, path: Path, *, nest_level: int = 0
) -> str:
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float, date, datetime)):
        return str(obj)
    if isinstance(obj, time):
        if obj.tzinfo:
            raise ValueError("TOML does not support offset times")
        return str(obj)
    if isinstance(obj, str):
        return format_string(
            obj,
            allow_multiline=ctx.allow_multiline
            or path in ctx.multiline_string_paths,
        )
    if isinstance(obj, ARRAY_TYPES):
        return format_inline_array(obj, ctx, path, nest_level)
    if isinstance(obj, Mapping):
        return format_inline_table(obj, ctx, path)

    # Lazy import to improve module import time
    from decimal import Decimal

    if isinstance(obj, Decimal):
        return format_decimal(obj)
    raise TypeError(
        f"Object of type '{type(obj).__qualname__}' is not TOML serializable"
    )


def format_decimal(obj: Decimal) -> str:
    if obj.is_nan():
        return "nan"
    if obj.is_infinite():
        return "-inf" if obj.is_signed() else "inf"
    dec_str = str(obj).lower()
    return dec_str if "." in dec_str or "e" in dec_str else dec_str + ".0"


def format_inline_table(obj: Mapping, ctx: Context, path: Path) -> str:
    # check cache first
    cache_key = (id(obj), path)
    if cache_key in ctx.inline_table_cache:
        return ctx.inline_table_cache[cache_key]

    if not obj:
        rendered = "{}"
    else:
        rendered = (
            "{ "
            + ", ".join(
                f"{format_key_part(k)} = {format_literal(v, ctx, path.key(k))}"
                for k, v in obj.items()
            )
            + " }"
        )
    ctx.inline_table_cache[cache_key] = rendered
    return rendered


def format_inline_array(
    obj: tuple | list, ctx: Context, path: Path, nest_level: int
) -> str:
    if not obj:
        return "[]"
    item_indent = ctx.indent_str * (1 + nest_level)
    closing_bracket_indent = ctx.indent_str * nest_level
    return (
        "[\n"
        + ",\n".join(
            item_indent
            + format_literal(item, ctx, path.index(i), nest_level=nest_level + 1)
            for i, item in enumerate(obj)
        )
        + f",\n{closing_bracket_indent}]"
    )


def format_key_part(part: str) -> str:
    try:
        only_bare_key_chars = BARE_KEY_CHARS.issuperset(part)
    except TypeError:
        raise TypeError(
            f"Invalid mapping key '{part}' of type '{type(part).__qualname__}'."
            " A string is required."
        ) from None

    if part and only_bare_key_chars:
        return part
    return format_string(part, allow_multiline=False)


def format_string(s: str, *, allow_multiline: bool) -> str:
    do_multiline = allow_multiline and "\n" in s
    if do_multiline:
        result = '"""\n'
    else:
        result = '"'

    pos = seq_start = 0
    while True:
        try:
            char = s[pos]
        except IndexError:
            result += s[seq_start:pos]
            if do_multiline:
                return result + '"""'
            return result + '"'
        if char in ILLEGAL_BASIC_STR_CHARS:
            result += s[seq_start:pos]
            if char in COMPACT_ESCAPES:
                if do_multiline and char == "\n":
                    result += "\n"
                else:
                    result += COMPACT_ESCAPES[char]
            else:
                result += "\\u" + hex(ord(char))[2:].rjust(4, "0")
            seq_start = pos + 1
        pos += 1


def is_aot(obj: Any) -> bool:
    """Decides if an object behaves as an array of tables (i.e. a nonempty list
    of dicts)."""
    return bool(
        isinstance(obj, ARRAY_TYPES)
        and obj
        and all(isinstance(v, Mapping) for v in obj)
    )


def is_suitable_inline_table(obj: Mapping, ctx: Context, path: Path) -> bool:
    """Use heuristics to decide if the inline-style representation is a good
    choice for a given table."""
    rendered_inline = f"{ctx.indent_str}{format_inline_table(obj, ctx, path)},"
    return len(rendered_inline) <= MAX_LINE_LENGTH and "\n" not in rendered_inline
