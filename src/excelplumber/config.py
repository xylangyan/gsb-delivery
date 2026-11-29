"""All tunable defaults in one place: ParseOptions, ChunkOptions, and
RecordDelivery."""

from collections.abc import Sequence
from dataclasses import dataclass

from .errors import ConfigError


@dataclass(frozen=True)
class ParseOptions:
    """Options controlling reading, structure detection, and typing.

    All defaults are chosen so that parse(path) with no options handles
    the common case. Ambiguity defaults follow the US convention
    (1,234.56 and month-first dates) and can be overridden via locale.
    """

    format: str | None = None
    sheet: str | None = None
    include_hidden: bool = False
    locale: str = "us"  # "us" -> 1,234.56  "eu" -> 1.234,56
    merge_policy: str = "propagate"  # or "blank"
    blank_row_gap: int = 2
    blank_col_gap: int = 1
    min_table_rows: int = 2
    header_scan_depth: int = 25
    profile_sample_rows: int = 200
    dtype_threshold: float = 0.8
    min_confidence: float = 0.5
    max_rows: int | None = None
    max_cells: int | None = None
    timeout_seconds: float | None = None
    encoding: str | None = None
    delimiter: str | None = None

    def __post_init__(self) -> None:
        if self.locale not in ("us", "eu"):
            raise ConfigError(f"locale must be 'us' or 'eu', got {self.locale!r}")
        if self.merge_policy not in ("propagate", "blank"):
            raise ConfigError(
                f"merge_policy must be 'propagate' or 'blank', got {self.merge_policy!r}"
            )
        if self.blank_row_gap < 1:
            raise ConfigError("blank_row_gap must be >= 1")
        if self.min_table_rows < 1:
            raise ConfigError("min_table_rows must be >= 1")
        if not 0.0 < self.dtype_threshold <= 1.0:
            raise ConfigError("dtype_threshold must be in (0, 1]")
        for name in ("max_rows", "max_cells"):
            v = getattr(self, name)
            if v is not None and v < 1:
                raise ConfigError(f"{name} must be >= 1 when set")
        if self.timeout_seconds is not None and self.timeout_seconds <= 0:
            raise ConfigError("timeout_seconds must be > 0 when set")


@dataclass(frozen=True)
class ChunkOptions:
    """Options controlling token-budgeted chunk packing."""

    max_tokens: int = 512
    wide_table_ratio: float = 0.5
    wide_strategy: str = "column_groups"  # or "sentences"
    serializer: str = "pipe"

    def __post_init__(self) -> None:
        if self.max_tokens < 16:
            raise ConfigError("max_tokens must be >= 16")
        if not 0.0 < self.wide_table_ratio < 1.0:
            raise ConfigError("wide_table_ratio must be in (0, 1)")
        if self.wide_strategy not in ("column_groups", "sentences"):
            raise ConfigError(
                f"wide_strategy must be 'column_groups' or 'sentences', got {self.wide_strategy!r}"
            )


@dataclass(frozen=True)
class RecordDelivery:
    """Opt-in record delivery for ``iter_chunks``.

    A record is one visible physical Excel row. Column groups each carry
    the key column plus the columns assigned to that group, and a record
    is only handed over once every group can fit it, so an ordinary batch
    covers the same records in every group.

    ``delivery_id``, ``sheet``, ``header_row``, ``key_column`` and
    ``groups`` are required when this object is supplied. ``header_row``
    is the header's physical row number; both 1-based (``1`` for A1) and
    0-based (``0`` for A1) are accepted. Each group is a column name, a
    ``[columns]`` list, a ``(name, [columns])`` pair, or a dict with
    ``name`` and ``columns``.

    A value that alone exceeds the budget is split into fragments on UTF-8
    character boundaries; other groups still deliver the record. A record
    that cannot fit even its smallest fragment goes to pending review and
    no other group delivers it either.
    """

    delivery_id: str
    sheet: str
    header_row: int
    key_column: str
    groups: Sequence[
        str | Sequence[str] | tuple[str, Sequence[str]] | dict
    ]

    def __post_init__(self) -> None:
        if not isinstance(self.delivery_id, str) or not self.delivery_id.strip():
            raise ConfigError("delivery_id must be a non-empty string")
        if not isinstance(self.sheet, str) or not self.sheet.strip():
            raise ConfigError("sheet must be a non-empty string")
        if not isinstance(self.header_row, int) or isinstance(self.header_row, bool):
            raise ConfigError("header_row must be an integer row number")
        if self.header_row < 0:
            raise ConfigError("header_row must be >= 0")
        if not isinstance(self.key_column, str) or not self.key_column.strip():
            raise ConfigError("key_column must be a non-empty column name")
        if isinstance(self.groups, (str, bytes, dict)) or not isinstance(
            self.groups, Sequence
        ):
            raise ConfigError("groups must be a sequence of column groups")
        if not self.groups:
            raise ConfigError("groups must contain at least one group")
        for group in self.groups:
            if isinstance(group, str):
                if not group.strip():
                    raise ConfigError("group column names must be non-empty")
                continue
            if isinstance(group, dict):
                name = group.get("name")
                columns = group.get("columns")
                if not isinstance(name, str) or not name.strip():
                    raise ConfigError("group dict needs a non-empty 'name'")
                self._check_group_columns(name, columns)
                continue
            if isinstance(group, (bytes,)) or not isinstance(group, Sequence):
                raise ConfigError(f"invalid group {group!r}")
            if len(group) == 2 and isinstance(group[0], str):
                name, columns = group
                if not name.strip():
                    raise ConfigError("group name must be a non-empty string")
                self._check_group_columns(name, columns)
                continue
            # A bare sequence of column names names the group after its
            # first column.
            for column in group:
                if not isinstance(column, str) or not column.strip():
                    raise ConfigError("group column names must be non-empty")
            if not group:
                raise ConfigError("a group must list at least one column")

    @staticmethod
    def _check_group_columns(name: str, columns) -> None:
        if isinstance(columns, (str, bytes)) or not isinstance(columns, Sequence):
            raise ConfigError(f"group {name!r} columns must be a sequence")
        if not columns:
            raise ConfigError(f"group {name!r} must list at least one column")
        for column in columns:
            if not isinstance(column, str) or not column.strip():
                raise ConfigError(f"group {name!r} column names must be non-empty")

    @property
    def header_index(self) -> int:
        """The header row as a 0-based physical row index.

        The example uses Excel's 1-based ``A1`` convention for the header,
        while the parser works in 0-based coordinates. A header in the very
        first row is therefore ambiguous; it reads the same either way.
        """
        return max(self.header_row - 1, 0)

    @property
    def group_specs(self) -> list[tuple[str, list[str], bool]]:
        """Normalized ``(name, columns, named)`` triples."""
        specs: list[tuple[str, list[str], bool]] = []
        for group in self.groups:
            if isinstance(group, str):
                specs.append((group, [group], False))
            elif isinstance(group, dict):
                specs.append(
                    (
                        group["name"],
                        [str(c) for c in group["columns"]],
                        True,
                    )
                )
            elif len(group) == 2 and isinstance(group[0], str):
                name, columns = group
                specs.append((name, [str(c) for c in columns], True))
            else:
                columns = [str(c) for c in group]
                specs.append((columns[0], columns, False))
        return specs
