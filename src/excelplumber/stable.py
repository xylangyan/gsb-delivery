"""Stable column naming and original-cell receipts for ingest pipelines.

When ``ParseOptions.stable_names`` is on, every physical source column gets
one stable name that never changes for the lifetime of the table stream,
and every emitted row carries a receipt mapping each delivered value back
to its original cell.

Naming rules (comparison trims whitespace and ignores case):

- A genuine (non-blank) title claims its original name first; among
  columns sharing one display name, the first column claims the base name.
- Any other column takes suffixes from ``_2`` up, skipping every name
  already assigned or reserved by a genuine title anywhere in the header.
- An untitled column is named ``column_N`` by its absolute 1-based Excel
  column index; conflicts use the same suffix rule.
- A column name, once delivered, is frozen for the whole column.
"""

from __future__ import annotations

from dataclasses import dataclass


def col_letter(col: int) -> str:
    """Excel-style letters for a 0-indexed absolute column (0 -> A)."""
    letters = ""
    n = col + 1
    while n:
        n, r = divmod(n - 1, 26)
        letters = chr(65 + r) + letters
    return letters


def _key(name: str) -> str:
    return name.strip().casefold()


class NameAllocator:
    """Assigns stable column names under the receiving-dock rules.

    Reserve every genuine title up front (``reserve``), then assign left to
    right with ``name_for``. Columns discovered mid-stream (ragged rows)
    call ``name_for`` with no title and get an absolute ``column_N`` name
    that never collides with names already delivered.
    """

    def __init__(self) -> None:
        self._reserved: set[str] = set()
        self._used: set[str] = set()
        self._by_col: dict[int, str] = {}

    def reserve(self, title: str) -> None:
        """Pre-claim a genuine title so duplicates and synthetics skip it."""
        key = _key(title)
        if key:
            self._reserved.add(key)

    def name_for(self, col: int, title: str | None = None) -> str:
        """The stable name for one absolute 0-indexed column."""
        if col in self._by_col:
            return self._by_col[col]
        text = (title or "").strip()
        genuine = bool(text)
        base = text if genuine else f"column_{col + 1}"
        key = _key(base)
        if key in self._used or (not genuine and key in self._reserved):
            k = 2
            while _key(f"{base}_{k}") in self._used | self._reserved:
                k += 1
            name = f"{base}_{k}"
        else:
            name = base
        self._used.add(_key(name))
        self._by_col[col] = name
        return name

    @property
    def assigned(self) -> dict[int, str]:
        """Absolute column -> stable name, for every column named so far."""
        return dict(self._by_col)


@dataclass(frozen=True)
class CellOrigin:
    """Receipt for one delivered value: where it physically came from.

    Coordinates are absolute and 0-indexed against the source sheet.
    """

    sheet: str
    row: int
    col: int

    @property
    def address(self) -> str:
        """A1-style address, e.g. ``E4``."""
        return f"{col_letter(self.col)}{self.row + 1}"

    def __str__(self) -> str:
        return f"{self.sheet}!{self.address}"


@dataclass(frozen=True)
class ColumnBinding:
    """Header owner: which physical column stands behind a stable name."""

    name: str
    source_col: int  # absolute 0-indexed column in the source sheet
    header: str | None = None  # genuine title text, or None when untitled

    @property
    def letter(self) -> str:
        """Excel-style column letters, e.g. ``E``."""
        return col_letter(self.source_col)


class StableRow(dict):
    """A delivered row: stable name -> value, plus per-cell receipts.

    Behaves like the plain dict rows from a normal parse, so existing
    consumers keep working. ``origin(name)`` returns the CellOrigin the
    value was read from, or None when this record did not provide that
    column (e.g. a column that only appeared in later rows).
    """

    def __init__(self, values: dict, origins: dict[str, CellOrigin]) -> None:
        super().__init__(values)
        self.origins: dict[str, CellOrigin] = dict(origins)

    def origin(self, name: str) -> CellOrigin | None:
        return self.origins.get(name)
