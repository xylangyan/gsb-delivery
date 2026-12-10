"""
Plan and write batches of character-array entries that must be delivered
simultaneously as a formatted (ascii) and an unformatted (binary) res file.

A work order describes the ordered plates (the elements of one keyword), the
adjacent positions where the sequence may be cut, and the capacity of each
end.  Both output files share one physical piece table: every cut is made
at the same original plate on both ends, so the ``n``-th occurrence of a
keyword in the formatted file always corresponds to the ``n``-th occurrence
in the unformatted file.

Capacity is measured from the bytes actually written, including record
headers and the formatting overhead of each format.  The provenance manifest
written next to the two files is deliberately not part of either capacity.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from os import PathLike
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

from ._formatted.write import formatted_write
from ._unformatted.write import unformatted_write
from .errors import ResfoSplitError

MAX_CHAR_WIDTH = 99
UNFORMATTED_HEADER_BYTES = 24
UNFORMATTED_CHAR_GROUP = 105
FORMATTED_STRINGS_PER_LINE = 7
FORMATTED_STR_ELEMENT_OVERHEAD = 3


def _plate_text(value: Any) -> str:
    if isinstance(value, (bytes, np.bytes_)):
        text = value.decode("ascii")
    elif isinstance(value, (str, np.str_)):
        text = str(value)
    else:
        raise ResfoSplitError(f"well plate must be text, got {type(value).__name__}")
    text = text.rstrip(" ")
    if not text:
        raise ResfoSplitError("well plate is empty after removing filler padding")
    try:
        text.encode("ascii")
    except UnicodeEncodeError as error:
        raise ResfoSplitError("well plates must be ascii text") from error
    if len(text) > MAX_CHAR_WIDTH:
        raise ResfoSplitError(
            f"well plate {text!r} is longer than {MAX_CHAR_WIDTH} characters"
        )
    if "'" in text:
        raise ResfoSplitError(
            "well plates containing a single quote cannot be written both ways"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ResfoSplitError("well plates must not contain control characters")
    return text


def _as_plate_sequence(plates: Iterable[Any], keyword: str) -> List[str]:
    if isinstance(plates, (str, bytes)):
        raise ResfoSplitError(f"plates for {keyword!r} must be a sequence, not text")
    result = [_plate_text(plate) for plate in plates]
    if not result:
        raise ResfoSplitError(f"plates for {keyword!r} must not be empty")
    return result


def _check_keyword(keyword: str) -> None:
    if not isinstance(keyword, str):
        raise ResfoSplitError("keyword must be a string")
    if len(keyword) != 8:
        raise ResfoSplitError(f"keyword {keyword!r} must have length exactly 8")
    try:
        keyword.encode("ascii")
    except UnicodeEncodeError as error:
        raise ResfoSplitError("keywords must be ascii text") from error
    if "'" in keyword:
        raise ResfoSplitError('keywords in formatted files cannot contain "\'"')


@dataclass(frozen=True)
class WorkOrder:
    """
    One keyword's plates and the allowed cut positions between them.

    :param keyword: The 8 character res keyword.
    :param plates: Ordered well plates.  Trailing filler padding is removed.
    :param cuts: Adjacent cut positions, where ``i`` means "between plate
        ``i - 1`` and plate ``i``".  ``0`` and ``len(plates)`` are always
        allowed.  Duplicate well names and duplicate cuts are allowed.
    """

    keyword: str
    plates: Sequence[Any]
    cuts: Sequence[int] = ()

    def __post_init__(self) -> None:
        _check_keyword(self.keyword)
        plates = _as_plate_sequence(self.plates, self.keyword)
        object.__setattr__(self, "plates", tuple(plates))
        size = len(plates)
        positions = {0, size}
        for cut in self.cuts:
            if isinstance(cut, bool) or not isinstance(cut, (int, np.integer)):
                raise ResfoSplitError(f"cut position {cut!r} is not an integer")
            cut = int(cut)
            if cut < 0 or cut > size:
                raise ResfoSplitError(
                    f"cut position {cut} is outside 0..{size} for {self.keyword!r}"
                )
            positions.add(cut)
        object.__setattr__(self, "cuts", tuple(sorted(positions)))

    @property
    def size(self) -> int:
        return len(self.plates)

    @property
    def cut_positions(self) -> List[int]:
        """The allowed cut positions as a sorted list."""
        return list(self.cuts)


def _coerce_order(value: Any) -> WorkOrder:
    if isinstance(value, WorkOrder):
        return value
    if isinstance(value, Mapping):
        allowed = {"keyword", "plates", "cuts"}
        unknown = set(value) - allowed
        if unknown:
            raise ResfoSplitError(
                "work order mapping has unknown keys: " + ", ".join(sorted(unknown))
            )
        if "keyword" not in value or "plates" not in value:
            raise ResfoSplitError("work order mapping needs keyword and plates")
        return WorkOrder(value["keyword"], value["plates"], value.get("cuts", ()))
    if isinstance(value, (tuple, list)) and len(value) in (2, 3):
        return WorkOrder(*value)
    raise ResfoSplitError(
        "orders must be WorkOrder instances, mappings or (keyword, plates[, cuts])"
    )


def _normalize_orders(orders: Iterable[WorkOrder]) -> List[WorkOrder]:
    if isinstance(orders, (WorkOrder, Mapping)):
        orders = [orders]
    result = [_coerce_order(order) for order in orders]
    if not result:
        raise ResfoSplitError("a work order needs at least one plate")
    seen = set()
    for order in result:
        if order.keyword in seen:
            raise ResfoSplitError(
                f"keyword {order.keyword!r} appears in more than one work order"
            )
        seen.add(order.keyword)
    return result


def _formatted_header_size(length: int) -> int:
    field = 1 + max(10, len(str(length)))
    return 2 + 8 + 1 + 1 + field + 2 + 4 + 1


def _check_width(width: int) -> None:
    if isinstance(width, bool) or not isinstance(width, (int, np.integer)):
        raise ResfoSplitError(f"width {width!r} is not an integer")
    if not 1 <= int(width) <= MAX_CHAR_WIDTH:
        raise ResfoSplitError(
            f"width {width} is outside the native range 1..{MAX_CHAR_WIDTH}"
        )


def formatted_piece_size(width: int, length: int) -> int:
    """
    Bytes that a formatted entry with ``length`` plates of ``width``
    characters occupies on disk, including its trailing newline.
    """
    _check_width(width)
    if length <= 0:
        raise ResfoSplitError("a piece must contain at least one plate")
    lines = (length + FORMATTED_STRINGS_PER_LINE - 1) // FORMATTED_STRINGS_PER_LINE
    overhead = length * (FORMATTED_STR_ELEMENT_OVERHEAD + width)
    return _formatted_header_size(length) + overhead + lines + 1


def unformatted_piece_size(width: int, length: int) -> int:
    """
    Bytes that an unformatted CHAR or C0nn entry with ``length`` plates of
    ``width`` characters occupies on disk.
    """
    _check_width(width)
    if length <= 0:
        raise ResfoSplitError("a piece must contain at least one plate")
    groups = (length + UNFORMATTED_CHAR_GROUP - 1) // UNFORMATTED_CHAR_GROUP
    return UNFORMATTED_HEADER_BYTES + length * width + 8 * groups


def _capacity(value: Optional[float], name: str) -> float:
    if value is None:
        return math.inf
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer)):
        raise ResfoSplitError(f"{name} must be a non-negative integer or None")
    value = float(value)
    if value < 0:
        raise ResfoSplitError(f"{name} must be a non-negative integer or None")
    return value


def _piece_cost(width: int, length: int) -> Tuple[int, int]:
    return formatted_piece_size(width, length), unformatted_piece_size(width, length)


@dataclass(frozen=True)
class Piece:
    """One physical piece, shared by both output files."""

    keyword: str
    order_index: int
    piece_index: int
    occurrence: int
    start: int
    stop: int
    width: int
    formatted_bytes: int
    unformatted_bytes: int
    formatted_offset: int
    unformatted_offset: int

    @property
    def length(self) -> int:
        return self.stop - self.start


@dataclass(frozen=True)
class EndLocation:
    """
    The location of a plate in one of the two output files.

    ``record_occurrence`` is the one based occurrence of this keyword
    (identical on both ends).  ``record_index`` is the zero based index of
    the record in the whole file, which differs between ends only if one end
    has records the other does not; both ends here always match.
    """

    record_occurrence: int
    record_index: int
    piece_index: int
    element_index: int
    byte_offset: int
    record_offset: int
    width: int


@dataclass(frozen=True)
class PlateLocation:
    """
    The true position of one original plate in both output files.

    ``original_index`` is the plate's zero based position in the work order,
    so duplicate well names are kept apart.  ``occurrence`` is the one based
    keyword occurrence (logical record number) and is identical on both ends.
    """

    keyword: str
    original_index: int
    plate: str
    occurrence: int
    piece_index: int
    formatted: EndLocation
    unformatted: EndLocation


@dataclass(frozen=True)
class SplitPlan:
    """
    The shared piece table plus the exact byte sizes and plate locations.

    :meth:`location` looks up an original plate by keyword and index.
    :meth:`manifest` returns the separate provenance record as a dictionary.
    """

    orders: Tuple[WorkOrder, ...]
    pieces: Tuple[Piece, ...]
    formatted_bytes: int
    unformatted_bytes: int
    formatted_limit: Union[int, float]
    unformatted_limit: Union[int, float]
    plate_locations: Tuple[PlateLocation, ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "_location_index",
            {
                (location.keyword, location.original_index): location
                for location in self.plate_locations
            },
        )

    @property
    def total_bytes(self) -> int:
        return self.formatted_bytes + self.unformatted_bytes

    @property
    def piece_table(self) -> Tuple[Piece, ...]:
        return self.pieces

    def location(self, keyword: str, original_index: int) -> PlateLocation:
        """Look up one original plate (not just its possibly duplicate name)."""
        try:
            return self._location_index[(keyword, int(original_index))]
        except KeyError:
            raise KeyError((keyword, original_index)) from None

    def locations(self, keyword: Optional[str] = None) -> Tuple[PlateLocation, ...]:
        """All plate locations, optionally restricted to one keyword."""
        if keyword is None:
            return self.plate_locations
        return tuple(
            location for location in self.plate_locations if location.keyword == keyword
        )

    def pieces_for(self, keyword: str) -> Tuple[Piece, ...]:
        """The records written for one keyword, in file order."""
        return tuple(piece for piece in self.pieces if piece.keyword == keyword)

    def manifest(self) -> Dict[str, Any]:
        """The separate provenance record, which is not part of the limits."""
        return {
            "format_version": 1,
            "formatted_bytes": self.formatted_bytes,
            "unformatted_bytes": self.unformatted_bytes,
            "formatted_limit": _json_limit(self.formatted_limit),
            "unformatted_limit": _json_limit(self.unformatted_limit),
            "pieces": [
                {
                    "keyword": piece.keyword,
                    "order": piece.order_index,
                    "piece": piece.piece_index,
                    "occurrence": piece.occurrence,
                    "start": piece.start,
                    "stop": piece.stop,
                    "width": piece.width,
                    "formatted_bytes": piece.formatted_bytes,
                    "unformatted_bytes": piece.unformatted_bytes,
                    "formatted_offset": piece.formatted_offset,
                    "unformatted_offset": piece.unformatted_offset,
                }
                for piece in self.pieces
            ],
            "plates": [
                {
                    "keyword": location.keyword,
                    "original_index": location.original_index,
                    "plate": location.plate,
                    "occurrence": location.occurrence,
                    "piece": location.piece_index,
                    "formatted": _end_location_dict(location.formatted),
                    "unformatted": _end_location_dict(location.unformatted),
                }
                for location in self.plate_locations
            ],
        }

    def write(
        self,
        formatted: Union[str, PathLike[str], Any],
        unformatted: Union[str, PathLike[str], Any],
        *,
        manifest: Optional[Union[str, PathLike[str], Any]] = None,
    ) -> None:
        """Write both files from this plan, optionally with a manifest."""
        formatted_stream, formatted_close = _open_text(formatted)
        try:
            for piece in self.pieces:
                order = self.orders[piece.order_index]
                values = list(order.plates[piece.start : piece.stop])
                formatted_write(formatted_stream, [(order.keyword, values)])
        finally:
            if formatted_close:
                formatted_stream.close()

        unformatted_stream, unformatted_close = _open_binary(unformatted)
        try:
            for piece in self.pieces:
                order = self.orders[piece.order_index]
                values = list(order.plates[piece.start : piece.stop])
                unformatted_write(
                    unformatted_stream,
                    [(order.keyword, np.array(values, dtype=f"|S{piece.width}"))],
                )
        finally:
            if unformatted_close:
                unformatted_stream.close()

        if isinstance(formatted, (str, PathLike)) and isinstance(
            unformatted, (str, PathLike)
        ):
            if os.path.getsize(formatted) != self.formatted_bytes:
                raise ResfoSplitError(
                    "formatted file size does not match the plan: "
                    f"{os.path.getsize(formatted)} != {self.formatted_bytes}"
                )
            if os.path.getsize(unformatted) != self.unformatted_bytes:
                raise ResfoSplitError(
                    "unformatted file size does not match the plan: "
                    f"{os.path.getsize(unformatted)} != {self.unformatted_bytes}"
                )
        if manifest is not None:
            _write_manifest(manifest, self.manifest())


def _json_limit(value: float) -> Optional[int]:
    return None if math.isinf(value) else int(value)


def _end_location_dict(location: EndLocation) -> Dict[str, int]:
    return {
        "record_occurrence": location.record_occurrence,
        "record_index": location.record_index,
        "piece": location.piece_index,
        "element_index": location.element_index,
        "byte_offset": location.byte_offset,
        "record_offset": location.record_offset,
        "width": location.width,
    }


def _is_path(filelike: Any) -> bool:
    return isinstance(filelike, (str, PathLike))


def _open_text(filelike: Union[str, PathLike[str], Any]) -> Tuple[Any, bool]:
    if _is_path(filelike):
        return open(filelike, "w", encoding="ascii", newline="\n"), True
    return filelike, False


def _open_binary(filelike: Union[str, PathLike[str], Any]) -> Tuple[Any, bool]:
    if _is_path(filelike):
        return open(filelike, "wb"), True
    return filelike, False


def _write_manifest(
    filelike: Union[str, PathLike[str], Any], data: Dict[str, Any]
) -> None:
    if _is_path(filelike):
        with open(filelike, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, indent=2, sort_keys=False)
            stream.write("\n")
    else:
        json.dump(data, filelike, indent=2, sort_keys=False)
        filelike.write("\n")


def _formatted_element_offset(piece: Piece, element: int) -> int:
    header = _formatted_header_size(piece.length)
    return (
        piece.formatted_offset
        + header
        + 2
        + element * (piece.width + FORMATTED_STR_ELEMENT_OVERHEAD)
        + element // FORMATTED_STRINGS_PER_LINE
    )


def _unformatted_element_offset(piece: Piece, element: int) -> int:
    return (
        piece.unformatted_offset
        + UNFORMATTED_HEADER_BYTES
        + 4
        + (element // UNFORMATTED_CHAR_GROUP) * 8
        + element * piece.width
    )


@dataclass
class _State:
    formatted: int
    unformatted: int
    pieces: int
    order: int = -1
    start: int = 0
    stop: int = 0
    width: int = 0
    parent: Optional["_State"] = None


def _prune(states: List[_State]) -> List[_State]:
    if not states:
        return []
    states.sort(key=lambda state: (state.formatted, state.unformatted, state.pieces))
    result: List[_State] = []
    best_unformatted = math.inf
    for state in states:
        if state.unformatted < best_unformatted:
            result.append(state)
            best_unformatted = state.unformatted
    return result


def _segment_costs(order: WorkOrder) -> Dict[Tuple[int, int], Tuple[int, int, int]]:
    positions = order.cut_positions
    lengths = [len(plate) for plate in order.plates]
    costs: Dict[Tuple[int, int], Tuple[int, int, int]] = {}
    for a_index, start in enumerate(positions):
        width = 0
        for stop in positions[a_index + 1 :]:
            for index in range(start, stop):
                width = max(width, lengths[index])
            length = stop - start
            formatted, unformatted = _piece_cost(width, length)
            costs[(start, stop)] = (width, formatted, unformatted)
    return costs


def _formatted_order_states(
    order_index: int,
    order: WorkOrder,
    incoming: List[_State],
    costs: Dict[Tuple[int, int], Tuple[int, int, int]],
    formatted_limit: float,
    unformatted_limit: float,
) -> List[_State]:
    """Advance the Pareto frontier of (formatted, unformatted) sizes."""
    positions = order.cut_positions
    states_at: Dict[int, List[_State]] = {positions[0]: list(incoming)}
    for b_index in range(1, len(positions)):
        stop = positions[b_index]
        candidates: List[_State] = []
        for a_index in range(b_index):
            start = positions[a_index]
            previous = states_at.get(start)
            if not previous:
                continue
            width, formatted, unformatted = costs[(start, stop)]
            for state in previous:
                new_formatted = state.formatted + formatted
                new_unformatted = state.unformatted + unformatted
                if new_formatted > formatted_limit:
                    continue
                if new_unformatted > unformatted_limit:
                    continue
                candidates.append(
                    _State(
                        new_formatted,
                        new_unformatted,
                        state.pieces + 1,
                        order_index,
                        start,
                        stop,
                        width,
                        state,
                    )
                )
        states_at[stop] = _prune(candidates)
    final = states_at[positions[-1]]
    return sorted(
        final,
        key=lambda state: (
            state.formatted,
            state.unformatted,
            state.pieces,
        ),
    )


def _least_layout(order: WorkOrder, side: str) -> Tuple[int, List[Tuple[int, int]]]:
    """The cheapest formatted-only (or binary-only) piece table."""
    positions = order.cut_positions
    costs = _segment_costs(order)
    best: Dict[int, int] = {positions[0]: 0}
    previous: Dict[int, int] = {}
    for b_index in range(1, len(positions)):
        stop = positions[b_index]
        value = math.inf
        chosen = positions[0]
        for a_index in range(b_index):
            start = positions[a_index]
            if start not in best:
                continue
            _, formatted, unformatted = costs[(start, stop)]
            cost = formatted if side == "formatted" else unformatted
            candidate = best[start] + cost
            if candidate < value:
                value = candidate
                chosen = start
        best[stop] = value
        previous[stop] = chosen
    pieces: List[Tuple[int, int]] = []
    stop = positions[-1]
    while stop != positions[0]:
        start = previous[stop]
        pieces.append((start, stop))
        stop = start
    pieces.reverse()
    return best[positions[-1]], pieces


def _minimum_side(orders: Sequence[WorkOrder], side: str) -> Tuple[int, List[int]]:
    totals = [_least_layout(order, side)[0] for order in orders]
    return sum(totals), totals


@dataclass(frozen=True)
class StuckBlock:
    """
    An indivisible run between consecutive allowed cuts that cannot fit on
    one side even when written alone.
    """

    keyword: str
    start: int
    stop: int
    side: str
    minimum_bytes: int
    limit: Union[int, float]


class SplitPlanError(ResfoSplitError):
    """
    Raised when no arrangement can satisfy both limits.

    :ivar blocked_sides: Sides that cannot be satisfied on their own
        (``"formatted"``, ``"unformatted"``), or ``("joint",)`` when each side
        fits alone but no shared piece table exists.
    :ivar stuck_blocks: Allowed runs that cannot fit on a side by themselves.
    :ivar diagnostics: The same information as a plain dictionary.
    """

    def __init__(
        self,
        message: str,
        *,
        blocked_sides: Sequence[str],
        stuck_blocks: Sequence[StuckBlock],
        diagnostics: Dict[str, Any],
    ) -> None:
        super().__init__(message)
        self.blocked_sides = tuple(blocked_sides)
        self.stuck_blocks = tuple(stuck_blocks)
        self.diagnostics = diagnostics


def _limiting_order(
    orders: Sequence[WorkOrder], side: str, limit: float
) -> Optional[Dict[str, Any]]:
    """The keyword whose cheapest layout consumes the largest share of ``limit``."""
    if math.isinf(limit):
        return None
    worst: Optional[Dict[str, Any]] = None
    worst_ratio = -1.0
    for order in orders:
        minimum, pieces = _least_layout(order, side)
        ratio = minimum / limit if limit else math.inf
        if ratio >= worst_ratio:
            worst_ratio = ratio
            worst = {
                "keyword": order.keyword,
                "minimum": minimum,
                "piece_runs": pieces,
            }
    return worst


def _diagnostics(
    orders: Sequence[WorkOrder],
    formatted_limit: float,
    unformatted_limit: float,
) -> Tuple[List[str], List[StuckBlock], Dict[str, Any]]:
    formatted_min, formatted_orders = _minimum_side(orders, "formatted")
    unformatted_min, unformatted_orders = _minimum_side(orders, "unformatted")
    blocked_sides: List[str] = []
    if formatted_min > formatted_limit:
        blocked_sides.append("formatted")
    if unformatted_min > unformatted_limit:
        blocked_sides.append("unformatted")
    if not blocked_sides:
        blocked_sides.append("joint")

    stuck_blocks: List[StuckBlock] = []
    for order in orders:
        positions = order.cut_positions
        costs = _segment_costs(order)
        for a_index, start in enumerate(positions[:-1]):
            stop = positions[a_index + 1]
            width, formatted, unformatted = costs[(start, stop)]
            if formatted > formatted_limit:
                stuck_blocks.append(
                    StuckBlock(
                        order.keyword,
                        start,
                        stop,
                        "formatted",
                        formatted,
                        formatted_limit,
                    )
                )
            if unformatted > unformatted_limit:
                stuck_blocks.append(
                    StuckBlock(
                        order.keyword,
                        start,
                        stop,
                        "unformatted",
                        unformatted,
                        unformatted_limit,
                    )
                )

    limiting_formatted = _limiting_order(orders, "formatted", formatted_limit)
    limiting_unformatted = _limiting_order(orders, "unformatted", unformatted_limit)

    diagnostics: Dict[str, Any] = {
        "blocked_sides": blocked_sides,
        "formatted_limit": _json_limit(formatted_limit),
        "unformatted_limit": _json_limit(unformatted_limit),
        "formatted_minimum": formatted_min,
        "unformatted_minimum": unformatted_min,
        "formatted_minimum_by_order": formatted_orders,
        "unformatted_minimum_by_order": unformatted_orders,
        "limiting_formatted_order": limiting_formatted,
        "limiting_unformatted_order": limiting_unformatted,
        "stuck_blocks": [
            {
                "keyword": block.keyword,
                "start": block.start,
                "stop": block.stop,
                "side": block.side,
                "minimum_bytes": block.minimum_bytes,
                "limit": _json_limit(block.limit),
                "controlling_plate_index": _controlling_plate(
                    next(order for order in orders if order.keyword == block.keyword),
                    block,
                ),
            }
            for block in stuck_blocks
        ],
    }
    return blocked_sides, stuck_blocks, diagnostics


def _controlling_plate(order: WorkOrder, block: StuckBlock) -> int:
    widths = [len(order.plates[index]) for index in range(block.start, block.stop)]
    return block.start + max(range(len(widths)), key=lambda index: widths[index])


def _message(
    blocked_sides: Sequence[str],
    stuck_blocks: Sequence[StuckBlock],
    diagnostics: Dict[str, Any],
) -> str:
    lines: List[str] = []
    if "formatted" in blocked_sides:
        lines.append(
            "formatted side blocked: minimum possible "
            f"{diagnostics['formatted_minimum']} bytes > "
            f"limit {diagnostics['formatted_limit']}"
        )
    if "unformatted" in blocked_sides:
        lines.append(
            "unformatted side blocked: minimum possible "
            f"{diagnostics['unformatted_minimum']} bytes > "
            f"limit {diagnostics['unformatted_limit']}"
        )
    if blocked_sides == ("joint",):
        lines.append(
            "joint arrangement blocked: each side fits alone "
            f"(minimum {diagnostics['formatted_minimum']} formatted, "
            f"{diagnostics['unformatted_minimum']} unformatted bytes), "
            "but they cannot share one piece table"
        )
    lines.extend(
        f"original plates {block.keyword}[{block.start}:{block.stop}] stuck on "
        f"{block.side} side: minimum {block.minimum_bytes} bytes > "
        f"limit {_json_limit(block.limit)}"
        for block in stuck_blocks
    )
    return "; ".join(lines)


def _chain(state: _State) -> List[_State]:
    result: List[_State] = []
    cursor: Optional[_State] = state
    while cursor is not None and cursor.order >= 0:
        result.append(cursor)
        cursor = cursor.parent
    result.reverse()
    return result


def _build_pieces(
    orders: Sequence[WorkOrder], state: _State
) -> Tuple[List[Piece], List[PlateLocation]]:
    chain = _chain(state)
    pieces: List[Piece] = []
    plate_locations: List[PlateLocation] = []
    formatted_offset = 0
    unformatted_offset = 0
    per_order_index: Dict[int, int] = {}
    for chosen in chain:
        order = orders[chosen.order]
        piece_index = per_order_index.get(chosen.order, 0)
        per_order_index[chosen.order] = piece_index + 1
        occurrence = piece_index + 1
        piece_formatted, piece_unformatted = _piece_cost(
            chosen.width, chosen.stop - chosen.start
        )
        piece = Piece(
            order.keyword,
            chosen.order,
            piece_index,
            occurrence,
            chosen.start,
            chosen.stop,
            chosen.width,
            piece_formatted,
            piece_unformatted,
            formatted_offset,
            unformatted_offset,
        )
        record_index = len(pieces)
        pieces.append(piece)
        for element, original_index in enumerate(range(chosen.start, chosen.stop)):
            formatted = EndLocation(
                occurrence,
                record_index,
                piece_index,
                element,
                _formatted_element_offset(piece, element),
                formatted_offset,
                chosen.width,
            )
            unformatted = EndLocation(
                occurrence,
                record_index,
                piece_index,
                element,
                _unformatted_element_offset(piece, element),
                unformatted_offset,
                chosen.width,
            )
            plate_locations.append(
                PlateLocation(
                    order.keyword,
                    original_index,
                    order.plates[original_index],
                    occurrence,
                    piece_index,
                    formatted,
                    unformatted,
                )
            )
        formatted_offset += piece_formatted
        unformatted_offset += piece_unformatted
    return pieces, plate_locations


def plan_split(
    orders: Union[WorkOrder, Iterable[WorkOrder]],
    formatted_limit: Optional[int] = None,
    unformatted_limit: Optional[int] = None,
    *,
    formatted_capacity: Optional[int] = None,
    unformatted_capacity: Optional[int] = None,
) -> SplitPlan:
    """
    Find the shared piece table with the smallest total number of bytes on
    disk that fits both independent limits.

    :param orders: One work order or an iterable of work orders (one per
        keyword).  Every order supplies its plates and allowed cuts.
    :param formatted_limit: Maximum actual byte size of the formatted file.
    :param unformatted_limit: Maximum actual byte size of the binary file.
    :param formatted_capacity: Alias for ``formatted_limit``.
    :param unformatted_capacity: Alias for ``unformatted_limit``.
    :raises SplitPlanError: If no shared piece table can meet both limits.
    """
    if formatted_capacity is not None:
        if formatted_limit is not None and formatted_limit != formatted_capacity:
            raise ResfoSplitError("formatted_limit and formatted_capacity disagree")
        formatted_limit = formatted_capacity
    if unformatted_capacity is not None:
        if unformatted_limit is not None and unformatted_limit != unformatted_capacity:
            raise ResfoSplitError("unformatted_limit and unformatted_capacity disagree")
        unformatted_limit = unformatted_capacity

    normalized = _normalize_orders(orders)
    formatted_limit = _capacity(formatted_limit, "formatted_limit")
    unformatted_limit = _capacity(unformatted_limit, "unformatted_limit")

    incoming = [_State(0, 0, 0)]
    for order_index, order in enumerate(normalized):
        costs = _segment_costs(order)
        incoming = _formatted_order_states(
            order_index,
            order,
            incoming,
            costs,
            formatted_limit,
            unformatted_limit,
        )
        if not incoming:
            blocked_sides, stuck_blocks, diagnostics = _diagnostics(
                normalized, formatted_limit, unformatted_limit
            )
            raise SplitPlanError(
                _message(blocked_sides, stuck_blocks, diagnostics),
                blocked_sides=blocked_sides,
                stuck_blocks=stuck_blocks,
                diagnostics=diagnostics,
            )

    feasible = [
        state
        for state in incoming
        if state.formatted <= formatted_limit and state.unformatted <= unformatted_limit
    ]
    if not feasible:
        blocked_sides, stuck_blocks, diagnostics = _diagnostics(
            normalized, formatted_limit, unformatted_limit
        )
        raise SplitPlanError(
            _message(blocked_sides, stuck_blocks, diagnostics),
            blocked_sides=blocked_sides,
            stuck_blocks=stuck_blocks,
            diagnostics=diagnostics,
        )
    best = min(
        feasible,
        key=lambda state: (
            state.formatted + state.unformatted,
            state.formatted,
            state.pieces,
        ),
    )
    pieces, plate_locations = _build_pieces(normalized, best)
    return SplitPlan(
        tuple(normalized),
        tuple(pieces),
        best.formatted,
        best.unformatted,
        formatted_limit,
        unformatted_limit,
        tuple(plate_locations),
    )


def write_split(
    orders: Union[WorkOrder, Iterable[WorkOrder]],
    formatted: Union[str, PathLike[str], Any],
    unformatted: Union[str, PathLike[str], Any],
    formatted_limit: Optional[int] = None,
    unformatted_limit: Optional[int] = None,
    *,
    manifest: Optional[Union[str, PathLike[str], Any]] = None,
    formatted_capacity: Optional[int] = None,
    unformatted_capacity: Optional[int] = None,
) -> SplitPlan:
    """
    Plan the shared piece table and write both output files.

    This is :func:`plan_split` followed by :meth:`SplitPlan.write`.
    """
    plan = plan_split(
        orders,
        formatted_limit,
        unformatted_limit,
        formatted_capacity=formatted_capacity,
        unformatted_capacity=unformatted_capacity,
    )
    plan.write(formatted, unformatted, manifest=manifest)
    return plan
