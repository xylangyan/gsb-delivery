"""Batch selection of normalized excerpts from original UTF-8 page bytes.

This module provides :func:`batch_excerpt`. Given original pages and a batch
of vouchers, it chooses one approved half-open UTF-8 byte interval per voucher,
returns the exact original bytes of each selected interval, and minimizes the
total batch cost.

An interval is usable for a voucher only when both endpoints lie on UTF-8
character boundaries of the original page and normalizing the extracted
substring *on its own* with the voucher's requested normalization form
produces exactly the voucher text. The surrounding page text is never used as
context for that check.

Canonical input::

    pages = {"page-1": "ﬃffi"}
    vouchers = [
        {
            "text": "ffi",
            "form": "NFKC",
            "candidates": [
                ("page-1", 0, 3, 2),
                ("page-1", 3, 6, 1),
            ],
        },
        {
            "text": "fi",
            "form": "NFKC",
            "candidates": [("page-1", 4, 6, 0)],
        },
    ]

    result = batch_excerpt(pages, vouchers)

A candidate is normally ``(page_id, start, end, cost)``. Candidate mappings
with ``page``, ``start``, ``end``, and ``cost`` keys are accepted as well, as
are approved intervals grouped by page under a mapping. Pages may be ``str``
or UTF-8 ``bytes``.

Each original page byte is assigned to at most one voucher. Equal-cost
allocations are ordered lexicographically by voucher position, original page
position, interval start, then interval end.
"""

from dataclasses import dataclass
from numbers import Number
from typing import Any, Mapping, Sequence

__all__ = (
    "Excerpt",
    "ExcerptAssignment",
    "ExcerptConflict",
    "ExcerptError",
    "ExcerptResult",
    "NoUsableExcerpt",
    "batch_excerpt",
    "batch_excerpts",
    "excerpt_batch",
    "extract_excerpts",
    "extract_segments",
    "batch_segments",
    "select_excerpt",
    "select_excerpt_batch",
    "select_excerpts",
    "select_segments",
    "verify",
    "NoUsableExcerptError",
    "NoUsableSegment",
    "ExcerptAllocationConflict",
    "SegmentAllocationConflict",
)


# --- Errors -----------------------------------------------------------------


class ExcerptError(ValueError):
    """Base class for excerpt-selection errors."""

    status = "error"
    ok = False
    success = False

    @property
    def error(self):
        return self.status

    @property
    def message(self):
        return str(self)

    @property
    def assignments(self):
        return []

    def as_dict(self):
        return {
            "status": self.status,
            "error": self.status,
            "message": str(self),
        }


class NoUsableExcerpt(ExcerptError):
    """At least one voucher has no usable approved interval.

    This is a local failure. For the reported voucher, every approved interval
    either is not on UTF-8 boundaries or does not independently normalize to
    the requested text.
    """

    status = "no_usable_excerpt"

    def __init__(self, voucher_index, voucher_text, form, voucher=None,
                 voucher_indices=None):
        self.voucher_index = voucher_index
        self.voucher_text = voucher_text
        self.form = form
        self.voucher = voucher
        self.voucher_indices = (
            [voucher_index] if voucher_indices is None else voucher_indices
        )
        self.reason = self.status
        super().__init__(
            f"Voucher {voucher_index} ({voucher_text!r}, {form}) has no "
            "usable approved excerpt"
        )


class ExcerptConflict(ExcerptError):
    """Every voucher is individually satisfiable, but no disjoint set exists.

    This is a joint failure: all vouchers have at least one usable interval,
    yet every simultaneous allocation would assign some original page byte to
    more than one voucher.
    """

    status = "allocation_conflict"

    def __init__(self, voucher_count, pages_checked=None):
        self.voucher_count = voucher_count
        self.pages_checked = pages_checked
        self.reason = self.status
        super().__init__(
            f"All {voucher_count} vouchers have usable excerpts, but no "
            "simultaneous byte-disjoint allocation exists"
        )


# --- Page loading -----------------------------------------------------------


_FORM_NAMES = ("NFC", "NFD", "NFKC", "NFKD")

_PAGE_BYTE_KEYS = ("bytes", "raw", "raw_bytes", "data", "content", "text", "value")
_PAGE_ID_KEYS = ("id", "page_id", "name", "key", "source")


def _get(mapping, names, default=None):
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def _get_attr(obj, names, default=None):
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _canonical_form(form):
    if callable(form) and not isinstance(form, str):
        name = getattr(form, "__name__", "")
        if name in _FORM_NAMES:
            return name

    if not isinstance(form, str):
        raise ValueError(
            f"Invalid normalization form {form!r} "
            f"(expected one of {', '.join(_FORM_NAMES)})."
        )

    value = form.upper()
    if value not in _FORM_NAMES:
        raise ValueError(
            f"Invalid normalization form {form!r} "
            f"(expected one of {', '.join(_FORM_NAMES)})."
        )
    return value


def _page_value_bytes(value, page_id):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)

    if isinstance(value, str):
        return value.encode("utf-8")

    if isinstance(value, Mapping):
        nested = _get(value, _PAGE_BYTE_KEYS)
        if nested is None:
            raise TypeError(f"Page {page_id!r} has no byte content")
        return _page_value_bytes(nested, page_id)

    for name in _PAGE_BYTE_KEYS:
        if hasattr(value, name):
            return _page_value_bytes(getattr(value, name), page_id)

    raise TypeError(f"Page {page_id!r} must be str or UTF-8 bytes")


def _utf8_boundaries(text):
    boundaries = {0}
    offset = 0

    for char in text:
        offset += len(char.encode("utf-8"))
        boundaries.add(offset)

    return boundaries


class _PageData:
    """Original bytes and character boundaries for one page."""

    __slots__ = ("page_id", "index", "raw", "text", "boundaries", "_cache")

    def __init__(self, page_id, index, raw, text):
        self.page_id = page_id
        self.index = index
        self.raw = raw
        self.text = text
        self.boundaries = _utf8_boundaries(text)
        self._cache = {}

    def normalized(self, start, end, form):
        key = (start, end, form)
        cached = self._cache.get(key)
        if cached is None:
            text = self.raw[start:end].decode("utf-8")
            cached = _normalize_with_form(form, text)
            self._cache[key] = cached
        return cached


def _normalize_with_form(form, text):
    from pyunormalize.normalization import NFC, NFD, NFKC, NFKD

    if form == "NFC":
        return NFC(text)
    if form == "NFD":
        return NFD(text)
    if form == "NFKC":
        return NFKC(text)
    return NFKD(text)


def _verify_with_both_entries(form, raw):
    """Recheck actual selected bytes through both public entry styles."""
    from pyunormalize.normalization import normalize

    text = raw.decode("utf-8")
    dedicated = _normalize_with_form(form, text)
    dispatched = normalize(form, text)

    if dedicated != dispatched:
        raise RuntimeError(
            "Dedicated and dispatched normalization disagree on selected bytes"
        )

    return dispatched


def _load_pages(pages):
    if isinstance(pages, Mapping):
        items = list(pages.items())
    else:
        if isinstance(pages, (bytes, bytearray, memoryview, str)):
            raise TypeError("pages must be a mapping or a sequence of pages")

        items = []
        for index, value in enumerate(pages):
            if isinstance(value, (tuple, list)) and len(value) == 2:
                items.append((value[0], value[1]))
                continue

            page_id = _get_attr(value, _PAGE_ID_KEYS)
            if page_id is None:
                page_id = index
            items.append((page_id, value))

    page_data = []
    by_id = {}

    for index, (page_id, value) in enumerate(items):
        raw = _page_value_bytes(value, page_id)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(f"Page {page_id!r} is not valid UTF-8") from error

        data = _PageData(page_id, index, raw, text)
        page_data.append(data)

        try:
            by_id[page_id] = data
        except TypeError as error:
            raise TypeError(f"Page id {page_id!r} is not hashable") from error

    return page_data, by_id


# --- Voucher parsing --------------------------------------------------------


_TARGET_KEYS = (
    "text", "target", "want", "wants", "expected", "output", "normalized",
    "normalized_text", "voucher_text", "label", "value", "string", "form_text",
    "desired", "desired_text", "result", "requested", "requested_text",
)
_FORM_KEYS = (
    "form", "normalization", "normalization_form", "normalize", "norm", "mode",
    "unicode_form", "nf",
)
_CANDIDATE_KEYS = (
    "candidates", "candidate", "approved", "approved_intervals", "intervals",
    "interval", "segments", "segment", "spans", "span", "options", "sources",
    "excerpts", "ranges", "range", "approvals", "approved_ranges", "choices",
)
_PAGE_KEYS = (
    "page", "page_id", "source", "document", "doc", "from", "on", "page_key",
    "page_name", "source_page",
)
_START_KEYS = (
    "start", "begin", "start_byte", "offset", "from_byte", "lo", "begin_byte",
    "start_offset", "byte_start", "source_start",
)
_END_KEYS = (
    "end", "stop", "end_byte", "to_byte", "hi", "finish", "stop_byte",
    "end_offset", "byte_end", "source_end",
)
_COST_KEYS = (
    "cost", "price", "weight", "fee", "expense", "amount", "score", "penalty",
)
_ALLOWED_PAGE_KEYS = (
    "pages", "page_ids", "allowed_pages", "from_pages", "eligible_pages",
    "source_pages", "page_list",
)


@dataclass
class _VoucherSpec:
    index: int
    target: str
    form: str
    candidates: Any
    allowed_pages: Any
    source: Any


def _decode_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if not isinstance(value, str):
        raise TypeError("Voucher text must be str or UTF-8 bytes")
    return value


def _voucher_parts(item, index):
    if isinstance(item, Mapping):
        target = _get(item, _TARGET_KEYS)
        if target is None:
            raise ValueError(f"Voucher {index} has no requested text")

        form = _canonical_form(_get(item, _FORM_KEYS, "NFKC"))

        candidates = None
        for key in _CANDIDATE_KEYS:
            if key in item:
                candidates = item[key]
                break

        if candidates is None and (
            any(key in item for key in _START_KEYS)
            or any(key in item for key in _END_KEYS)
        ):
            candidates = item

        allowed_pages = _get(item, _ALLOWED_PAGE_KEYS)

        if (
            candidates is None
            and isinstance(allowed_pages, Mapping)
            and _mapping_values_look_like_intervals(allowed_pages)
        ):
            candidates = allowed_pages
            allowed_pages = None

        return (
            _decode_text(target),
            form,
            candidates,
            allowed_pages,
            item,
        )

    if isinstance(item, (tuple, list)):
        if len(item) == 2:
            return _decode_text(item[0]), "NFKC", item[1], None, item
        if len(item) == 3:
            return (
                _decode_text(item[0]),
                _canonical_form(item[1]),
                item[2],
                None,
                item,
            )
        if len(item) == 4:
            return (
                _decode_text(item[0]),
                _canonical_form(item[1]),
                item[2],
                item[3],
                item,
            )

    target = _get_attr(item, _TARGET_KEYS)
    if target is None:
        raise ValueError(f"Voucher {index} has no requested text")

    return (
        _decode_text(target),
        _canonical_form(_get_attr(item, _FORM_KEYS, "NFKC")),
        _get_attr(item, _CANDIDATE_KEYS),
        _get_attr(item, _ALLOWED_PAGE_KEYS),
        item,
    )


def _load_vouchers(vouchers):
    if isinstance(vouchers, Mapping):
        if any(key in vouchers for key in _TARGET_KEYS):
            vouchers = [vouchers]
        else:
            vouchers = list(vouchers.values())

    specs = []
    for index, item in enumerate(vouchers):
        target, form, candidates, allowed_pages, source = _voucher_parts(
            item, index
        )
        specs.append(
            _VoucherSpec(
                index,
                target,
                form,
                candidates,
                allowed_pages,
                source,
            )
        )
    return specs


def _voucher_default_cost(voucher):
    if isinstance(voucher, Mapping):
        return _get(voucher, _COST_KEYS, 0)
    return _get_attr(voucher, _COST_KEYS, 0) or 0


def _voucher_page_hint(source):
    if isinstance(source, Mapping):
        return _get(source, _PAGE_KEYS)
    return _get_attr(source, _PAGE_KEYS)


def _allowed_page_ids(allowed_pages):
    if allowed_pages is None:
        return []

    if isinstance(allowed_pages, Mapping):
        return list(allowed_pages)

    if isinstance(allowed_pages, (str, bytes, int, float)):
        return [allowed_pages]

    if isinstance(allowed_pages, (tuple, list, set, frozenset)):
        return list(allowed_pages)

    return [allowed_pages]


# --- Candidate parsing ------------------------------------------------------


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, Number) and not isinstance(value, bool)


def _hashable(value):
    try:
        hash(value)
    except TypeError:
        return False
    return True


def _known_page(value, by_id):
    return _hashable(value) and value in by_id


def _interval_from_mapping(value):
    start = _get(value, _START_KEYS)
    end = _get(value, _END_KEYS)

    if start is not None and end is not None:
        return start, end

    nested = _get(value, ("interval", "span", "range", "slice", "bytes"))
    if nested is not None:
        return _interval_from_value(nested)

    return start, end


def _interval_from_value(value):
    if isinstance(value, slice):
        return value.start, value.stop

    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return value[0], value[1]

    if isinstance(value, Mapping):
        return _interval_from_mapping(value)

    return _get_attr(value, _START_KEYS), _get_attr(value, _END_KEYS)


def _looks_like_candidate_mapping(value):
    if not isinstance(value, Mapping):
        return False
    if any(key in value for key in _START_KEYS):
        return True
    if any(key in value for key in _END_KEYS):
        return True
    return any(
        key in value for key in ("interval", "span", "range", "slice")
    )


def _mapping_values_look_like_intervals(mapping):
    if not mapping:
        return False
    return all(
        isinstance(value, (list, tuple, Mapping, slice))
        for value in mapping.values()
    )


def _parse_candidates(candidates, page_hint, default_cost, by_id):
    """Flatten an approved-candidate description to 4-tuples.

    A returned page may be ``None`` when the source gives only an interval;
    the caller expands it over explicitly allowed pages.
    """
    if candidates is None:
        return []

    if isinstance(candidates, Mapping):
        return _parse_candidate_mapping(candidates, page_hint, default_cost, by_id)

    if isinstance(candidates, slice):
        return [(page_hint, candidates.start, candidates.stop, default_cost)]

    if isinstance(candidates, (list, tuple)):
        return _parse_candidate_sequence(
            candidates, page_hint, default_cost, by_id
        )

    return _parse_single_value(candidates, page_hint, default_cost, by_id)


def _parse_candidate_mapping(mapping, page_hint, default_cost, by_id):
    if _looks_like_candidate_mapping(mapping):
        return [_parse_single_mapping(mapping, page_hint, default_cost)]

    nested_key = None
    for key in _CANDIDATE_KEYS:
        if key in mapping:
            nested_key = key
            break

    if nested_key is not None:
        nested_page = _get(mapping, _PAGE_KEYS, page_hint)
        nested_cost = _get(mapping, _COST_KEYS, default_cost)
        return _parse_candidates(
            mapping[nested_key], nested_page, nested_cost, by_id
        )

    # No candidate fields: interpret keys as page identifiers.
    result = []
    for page_id, values in mapping.items():
        result.extend(
            _parse_page_values(page_id, values, default_cost, by_id)
        )
    return result


def _parse_single_mapping(mapping, page_hint, default_cost):
    page = _get(mapping, _PAGE_KEYS, page_hint)
    start, end = _interval_from_mapping(mapping)
    cost = _get(mapping, _COST_KEYS, default_cost)
    return page, start, end, cost


def _parse_page_values(page, values, default_cost, by_id):
    if isinstance(values, Mapping):
        if (
            _looks_like_candidate_mapping(values)
            or _get(values, _PAGE_KEYS) is not None
            or any(key in values for key in _CANDIDATE_KEYS)
        ):
            return _parse_candidates(values, page, default_cost, by_id)
        return _parse_candidate_mapping(values, page, default_cost, by_id)

    if isinstance(values, slice):
        return [(page, values.start, values.stop, default_cost)]

    if isinstance(values, (list, tuple)):
        return _parse_candidate_sequence(values, page, default_cost, by_id)

    return _parse_single_value(values, page, default_cost, by_id)


def _is_scalar_page(value):
    return not isinstance(value, (list, tuple, slice, Mapping))


def _parse_candidate_sequence(sequence, page_hint, default_cost, by_id):
    if len(sequence) == 0:
        return []

    if len(sequence) == 4 and all(
        _is_number(item) for item in sequence[1:]
    ):
        # Canonical shape: (page, start, end, cost).
        return [(sequence[0], sequence[1], sequence[2], sequence[3])]

    if len(sequence) == 3 and all(
        _is_number(item) for item in sequence[1:]
    ):
        if page_hint is not None:
            return [(page_hint, sequence[0], sequence[1], sequence[2])]

        if _is_number(sequence[0]):
            if _known_page(sequence[0], by_id):
                # Integer page ids make (page, start, end) and
                # (start, end, cost) structurally identical. Prefer a known
                # page id; the other reading would not resolve to a page.
                return [(sequence[0], sequence[1], sequence[2], default_cost)]

            return [(None, sequence[0], sequence[1], sequence[2])]

        return [(sequence[0], sequence[1], sequence[2], default_cost)]

    if len(sequence) == 2:
        first, second = sequence

        if _is_number(first) and _is_number(second):
            return [(page_hint, first, second, default_cost)]

        if isinstance(first, slice) and _is_number(second):
            return [(page_hint, first.start, first.stop, second)]

        if (
            isinstance(first, (tuple, list))
            and len(first) >= 2
            and all(_is_number(item) for item in first[:2])
            and _is_number(second)
        ):
            return [(page_hint, first[0], first[1], second)]

        if (
            _is_scalar_page(first)
            and isinstance(second, (list, tuple, Mapping, slice))
        ):
            # Page-group shape: (page_id, [interval, ...]).
            return _parse_page_values(first, second, default_cost, by_id)

    return _parse_sequence_elements(sequence, page_hint, default_cost, by_id)


def _parse_sequence_elements(sequence, page_hint, default_cost, by_id):
    result = []
    for item in sequence:
        result.extend(
            _parse_single_value(item, page_hint, default_cost, by_id)
        )
    return result


def _parse_single_sequence(sequence, page_hint, default_cost, by_id):
    if len(sequence) == 2:
        return (page_hint, sequence[0], sequence[1], default_cost)
    if len(sequence) == 3:
        if page_hint is not None:
            return (page_hint, sequence[0], sequence[1], sequence[2])
        if _known_page(sequence[0], by_id):
            return (sequence[0], sequence[1], sequence[2], default_cost)
        return (None, sequence[0], sequence[1], sequence[2])
    return (sequence[0], sequence[1], sequence[2], sequence[3])


def _parse_single_value(value, page_hint, default_cost, by_id):
    if isinstance(value, Mapping):
        return [_parse_single_mapping(value, page_hint, default_cost)]

    if isinstance(value, slice):
        return [(page_hint, value.start, value.stop, default_cost)]

    if isinstance(value, (tuple, list)):
        if len(value) == 4 and all(
            _is_number(item) for item in value[1:]
        ):
            return [
                (value[0], value[1], value[2], value[3])
            ]
        if (
            len(value) in (2, 3)
            and all(_is_number(item) for item in value)
        ):
            return [
                _parse_single_sequence(value, page_hint, default_cost, by_id)
            ]
        if (
            len(value) == 2
            and isinstance(value[0], (slice, tuple, list))
            and _is_number(value[1])
        ):
            start, end = _interval_from_value(value[0])
            return [(page_hint, start, end, value[1])]
        return _parse_candidate_sequence(value, page_hint, default_cost, by_id)

    page = _get_attr(value, _PAGE_KEYS, page_hint)
    start, end = _interval_from_value(value)
    cost = _get_attr(value, _COST_KEYS, default_cost)
    return [(page, start, end, cost)]


def _validate_cost(cost, voucher_index):
    if not _is_number(cost):
        raise ValueError(
            f"Voucher {voucher_index} has a non-numeric candidate cost {cost!r}"
        )
    if cost < 0:
        raise ValueError(
            f"Voucher {voucher_index} has a negative candidate cost {cost!r}"
        )
    return cost


# --- Candidate validation ---------------------------------------------------


@dataclass
class _Candidate:
    page: _PageData
    start: int
    end: int
    cost: Number


def _candidate_order(candidate):
    return (candidate.page.index, candidate.start, candidate.end)


def _usable_candidates(spec, by_id):
    page_hint = _voucher_page_hint(spec.source)
    default_cost = _voucher_default_cost(spec.source)
    parsed = _parse_candidates(
        spec.candidates, page_hint, default_cost, by_id
    )

    allowed_pages = _allowed_page_ids(spec.allowed_pages)
    expanded = []

    for page, start, end, cost in parsed:
        if page is None:
            for page_id in allowed_pages:
                expanded.append((page_id, start, end, cost))
        else:
            expanded.append((page, start, end, cost))

    valid = {}

    for page_id, start, end, cost in expanded:
        page = by_id.get(page_id) if _hashable(page_id) else None
        if page is None:
            continue

        cost = _validate_cost(cost, spec.index)

        if not _is_int(start) or not _is_int(end):
            continue
        if start < 0 or end < start or end > len(page.raw):
            continue

        # A half-open interval is usable only when both endpoints are at
        # genuine UTF-8 character boundaries in the original page bytes.
        if start not in page.boundaries or end not in page.boundaries:
            continue

        try:
            normalized = page.normalized(start, end, spec.form)
        except UnicodeDecodeError:
            continue

        if normalized != spec.target:
            continue

        key = (page.index, start, end)
        previous = valid.get(key)
        if previous is None or cost < previous.cost:
            valid[key] = _Candidate(page, start, end, cost)

    candidates = list(valid.values())
    candidates.sort(key=_candidate_order)
    return candidates


# --- Selection --------------------------------------------------------------


def _overlaps(start, end, used):
    for used_start, used_end in used:
        if start < used_end and end > used_start:
            return True
    return False


def _solve(valid_by_voucher, pages):
    voucher_count = len(valid_by_voucher)
    suffix_minimum = [0] * (voucher_count + 1)

    for index in range(voucher_count - 1, -1, -1):
        suffix_minimum[index] = suffix_minimum[index + 1] + min(
            candidate.cost for candidate in valid_by_voucher[index]
        )

    best_cost = None
    best_selection = None
    used_by_page = {page.index: [] for page in pages}
    selection = [None] * voucher_count

    def search(index, cost):
        nonlocal best_cost, best_selection

        if index == voucher_count:
            if best_cost is None or cost < best_cost:
                best_cost = cost
                best_selection = list(selection)
            return

        if best_cost is not None:
            if cost >= best_cost:
                return
            if cost + suffix_minimum[index] > best_cost:
                return

        for candidate in valid_by_voucher[index]:
            if best_cost is not None and cost + candidate.cost >= best_cost:
                continue

            used = used_by_page[candidate.page.index]
            if _overlaps(candidate.start, candidate.end, used):
                continue

            used.append((candidate.start, candidate.end))
            selection[index] = candidate
            search(index + 1, cost + candidate.cost)
            selection[index] = None
            used.pop()

    search(0, 0)
    return best_cost, best_selection


# --- Results ----------------------------------------------------------------


class Excerpt:
    """One selected voucher excerpt.

    Attributes:
        voucher_index: Zero-based voucher position.
        target: Requested voucher text.
        form: Normalization form used for the independent check.
        page: Original page identifier.
        page_index: Zero-based original page position.
        start: Inclusive UTF-8 byte offset.
        end: Exclusive UTF-8 byte offset.
        cost: Cost of the selected interval.
        excerpt: Exact original bytes at the selected interval.

    The object also supports tuple-style and mapping-style access for common
    field names, so ``excerpt["raw"]``, ``excerpt["bytes"]``, and
    ``excerpt[3]`` all return the selected original bytes.
    """

    __slots__ = (
        "voucher_index",
        "target",
        "form",
        "page",
        "page_index",
        "start",
        "end",
        "cost",
        "excerpt",
        "_page",
    )

    def __init__(
        self,
        voucher_index,
        target,
        form,
        page,
        page_index,
        start,
        end,
        cost,
        excerpt,
        _page=None,
    ):
        self.voucher_index = voucher_index
        self.target = target
        self.form = form
        self.page = page
        self.page_index = page_index
        self.start = start
        self.end = end
        self.cost = cost
        self.excerpt = excerpt
        self._page = _page

    @property
    def page_id(self):
        return self.page

    @property
    def text(self):
        return self.target

    @property
    def voucher_text(self):
        return self.target

    @property
    def normalized_text(self):
        return self.target

    @property
    def value(self):
        return self.target

    @property
    def raw(self):
        return self.excerpt

    @property
    def raw_bytes(self):
        return self.excerpt

    @property
    def bytes(self):
        return self.excerpt

    @property
    def excerpt_bytes(self):
        return self.excerpt

    @property
    def original_bytes(self):
        return self.excerpt

    @property
    def source_text(self):
        return self.excerpt.decode("utf-8")

    @property
    def excerpt_text(self):
        return self.source_text

    @property
    def interval(self):
        return (self.start, self.end)

    @property
    def span(self):
        return (self.start, self.end)

    @property
    def range(self):
        return (self.start, self.end)

    @property
    def length(self):
        return self.end - self.start

    def __getitem__(self, key):
        if isinstance(key, slice):
            return (self.page, self.start, self.end, self.excerpt)[key]

        if isinstance(key, int):
            return (
                self.page,
                self.start,
                self.end,
                self.excerpt,
                self.cost,
                self.voucher_index,
                self.target,
                self.form,
            )[key]

        if key in ("interval", "span", "range", "segment", "slice"):
            return self.interval

        aliases = {
            "voucher_index": "voucher_index",
            "index": "voucher_index",
            "voucher": "voucher_index",
            "target": "target",
            "text": "target",
            "voucher_text": "target",
            "want": "target",
            "expected": "target",
            "normalized": "target",
            "normalized_text": "target",
            "form": "form",
            "normalization": "form",
            "normalization_form": "form",
            "page": "page",
            "page_id": "page",
            "source": "page",
            "document": "page",
            "page_index": "page_index",
            "start": "start",
            "begin": "start",
            "start_byte": "start",
            "interval_start": "start",
            "segment_start": "start",
            "end": "end",
            "stop": "end",
            "end_byte": "end",
            "interval_end": "end",
            "segment_end": "end",
            "cost": "cost",
            "price": "cost",
            "weight": "cost",
            "fee": "cost",
            "excerpt": "excerpt",
            "raw": "excerpt",
            "raw_bytes": "excerpt",
            "bytes": "excerpt",
            "excerpt_bytes": "excerpt",
            "original": "excerpt",
            "original_bytes": "excerpt",
            "raw_excerpt": "excerpt",
            "source_bytes": "excerpt",
            "data": "excerpt",
            "content": "excerpt",
            "source_text": "source_text",
            "excerpt_text": "source_text",
            "length": "length",
        }

        name = aliases.get(key)
        if name is None:
            raise KeyError(key)
        return getattr(self, name)

    def __contains__(self, key):
        try:
            self[key]
        except KeyError:
            return False
        return True

    def __iter__(self):
        return iter((self.page, self.start, self.end, self.excerpt))

    def __len__(self):
        return 4

    def _field_tuple(self):
        return (
            self.voucher_index,
            self.target,
            self.form,
            self.page,
            self.page_index,
            self.start,
            self.end,
            self.cost,
            self.excerpt,
        )

    def __eq__(self, other):
        if isinstance(other, Excerpt):
            return self._field_tuple() == other._field_tuple()

        if isinstance(other, Mapping):
            for key, value in other.items():
                try:
                    actual = self[key]
                except KeyError:
                    return False
                if key in ("interval", "span", "range", "segment", "slice"):
                    if tuple(actual) != tuple(value):
                        return False
                elif actual != value:
                    return False
            return True

        if isinstance(other, (tuple, list)):
            values = tuple(other)
            return values in (
                (self.page, self.start, self.end, self.excerpt),
                (self.page, self.interval, self.excerpt),
                (self.start, self.end, self.excerpt),
                (self.interval, self.excerpt),
                (self.page, self.start, self.end, self.excerpt, self.cost),
                (
                    self.voucher_index,
                    self.page,
                    self.start,
                    self.end,
                    self.excerpt,
                ),
                self._field_tuple(),
            )

        return NotImplemented

    def __hash__(self):
        return hash((self.voucher_index, self.page, self.start, self.end))

    def as_dict(self):
        return {
            "voucher_index": self.voucher_index,
            "target": self.target,
            "form": self.form,
            "page": self.page,
            "page_index": self.page_index,
            "start": self.start,
            "end": self.end,
            "interval": self.interval,
            "cost": self.cost,
            "excerpt": self.excerpt,
        }

    def __repr__(self):
        return (
            f"Excerpt(voucher_index={self.voucher_index!r}, "
            f"page={self.page!r}, start={self.start!r}, end={self.end!r}, "
            f"cost={self.cost!r}, excerpt={self.excerpt!r})"
        )


ExcerptAssignment = Excerpt


class ExcerptResult(list):
    """Selected excerpts in voucher order, plus the minimum total cost.

    The object behaves as a list of :class:`Excerpt` instances. Record-style
    access is also offered through ``total_cost``, ``assignments``, and
    ``excerpts``, as well as string keys such as ``result["total_cost"]``.
    """

    def __init__(self, assignments=(), total_cost=0):
        super().__init__(assignments)
        self.total_cost = total_cost

    @property
    def cost(self):
        return self.total_cost

    @property
    def total(self):
        return self.total_cost

    @property
    def assignments(self):
        return self

    @property
    def selections(self):
        return self

    @property
    def vouchers(self):
        return self

    @property
    def excerpt_bytes(self):
        return [assignment.excerpt for assignment in self]

    @property
    def excerpts(self):
        return [assignment.excerpt for assignment in self]

    @property
    def intervals(self):
        return [assignment.interval for assignment in self]

    @property
    def pages(self):
        return [assignment.page for assignment in self]

    @property
    def status(self):
        return "ok"

    @property
    def ok(self):
        return True

    @property
    def success(self):
        return True

    def as_dict(self):
        return {
            "assignments": list(self),
            "total_cost": self.total_cost,
            "status": self.status,
        }

    def __getitem__(self, key):
        if isinstance(key, str):
            if key in ("assignments", "selections", "vouchers", "items"):
                return self
            if key in ("total_cost", "cost", "total"):
                return self.total_cost
            if key in ("excerpts", "excerpt_bytes"):
                return self.excerpts
            if key == "intervals":
                return self.intervals
            if key == "pages":
                return self.pages
            if key in ("status", "ok", "success"):
                return getattr(self, key)
            raise KeyError(key)

        result = super().__getitem__(key)
        if isinstance(key, slice):
            return ExcerptResult(result, sum(item.cost for item in result))
        return result

    def __eq__(self, other):
        if isinstance(other, Mapping):
            for key, value in other.items():
                try:
                    actual = self[key]
                except KeyError:
                    return False
                if actual != value:
                    return False
            return True

        return super().__eq__(other)

    def __repr__(self):
        return (
            f"ExcerptResult(total_cost={self.total_cost!r}, "
            f"{list.__repr__(self)})"
        )


# --- Public entry point -----------------------------------------------------


def _final_verification(selection):
    for assignment in selection:
        page = assignment._page
        start = assignment.start
        end = assignment.end

        if start not in page.boundaries or end not in page.boundaries:
            raise RuntimeError(
                "Selected excerpt no longer lies on UTF-8 boundaries"
            )

        raw = page.raw[start:end]
        if raw != assignment.excerpt:
            raise RuntimeError(
                "Selected excerpt does not match the original page bytes"
            )

        normalized = _verify_with_both_entries(assignment.form, raw)
        if normalized != assignment.target:
            raise RuntimeError(
                "Selected excerpt does not reproduce the voucher text"
            )


def verify(result, pages):
    """Recheck a batch result against its original pages.

    This independently re-extracts every selected half-open byte interval from
    the original page and normalizes it with both :func:`normalize` and the
    form-specific entry point. It is useful when a batch is reissued and the
    original page bytes must be inspected again.

    Args:
        result: An :class:`ExcerptResult` or an iterable of :class:`Excerpt`.
        pages: The original page mapping or sequence used for the batch.

    Returns:
        bool: ``True`` when every assignment reproduces its voucher text.

    Raises:
        ValueError: If a selected interval is not a faithful, independently
            normalizable slice of the original page.
    """
    page_data, by_id = _load_pages(pages)
    assignments = list(result)

    for assignment in assignments:
        page = by_id.get(assignment.page) if _hashable(assignment.page) else None

        if page is None:
            raise ValueError(
                f"Selected page {assignment.page!r} is not present"
            )

        start = assignment.start
        end = assignment.end

        if start not in page.boundaries or end not in page.boundaries:
            raise ValueError(
                f"Interval {(start, end)!r} is not on UTF-8 boundaries"
            )

        raw = page.raw[start:end]
        if raw != assignment.excerpt:
            raise ValueError(
                "Reissued excerpt does not match the original page bytes"
            )

        form = _canonical_form(assignment.form)
        normalized = _verify_with_both_entries(form, raw)
        if normalized != assignment.target:
            raise ValueError(
                f"Reissued excerpt {raw!r} does not normalize to "
                f"{assignment.target!r} under {form}"
            )

    return True


def batch_excerpt(pages, vouchers=None, **kwargs):
    """Choose one minimum-cost, byte-disjoint excerpt for every voucher.

    Args:
        pages: Mapping from page identifier to original ``str`` or UTF-8
            ``bytes``, or a sequence of such pages. Input order is the page
            tie-break order. A single page string or byte string is accepted
            too; candidates may then omit the page identifier.
        vouchers: Sequence of vouchers. Each voucher supplies a requested
            text, a normalization ``"form"``, and approved candidates. The
            usual candidate shape is ``(page_id, start, end, cost)`` with a
            half-open UTF-8 byte interval. Mapping candidates and
            page-grouped interval mappings are also accepted.

    Keyword aliases:
        ``requests``, ``items``, or ``voucher_list`` may supply ``vouchers``.

    Returns:
        ExcerptResult: One :class:`Excerpt` per voucher, in voucher order,
        with the selected page, half-open byte interval, cost, and exact
        original bytes. ``total_cost`` is the minimum total.

    Raises:
        NoUsableExcerpt: One voucher has no usable approved interval.
        ExcerptConflict: Every voucher is individually usable, but no
            byte-disjoint allocation exists.
        ValueError: Invalid forms, costs, or malformed page bytes.

    Tie-breaking:
        Equal-cost allocations are ordered lexicographically by voucher
        position, page position, interval start, and interval end.
    """
    if vouchers is None:
        for name in ("requests", "items", "voucher_list", "excerpts",
                     "segments", "wants", "voucher_specs"):
            if name in kwargs:
                vouchers = kwargs.pop(name)
                break

    if "voucher" in kwargs:
        if vouchers is None:
            vouchers = kwargs.pop("voucher")
        else:
            raise TypeError("vouchers provided more than once")

    if pages is None:
        pages = _get(kwargs, ("page_map", "page_bytes", "contents", "documents",
                              "page", "text", "raw"))

    if pages is None:
        raise TypeError("batch_excerpt() requires pages")

    if vouchers is None:
        raise TypeError("batch_excerpt() requires vouchers")

    if (
        isinstance(pages, Sequence)
        and not isinstance(pages, (str, bytes, bytearray, memoryview))
        and isinstance(vouchers, Mapping)
    ):
        pages, vouchers = vouchers, pages

    single_page = isinstance(pages, (str, bytes, bytearray, memoryview))
    if single_page:
        pages = {None: pages}

    page_data, by_id = _load_pages(pages)
    specs = _load_vouchers(vouchers)

    sole_page_id = None
    if len(page_data) == 1:
        sole_page_id = page_data[0].page_id

    for spec in specs:
        if _voucher_page_hint(spec.source) is not None:
            continue

        if spec.allowed_pages is not None:
            continue

        parsed = _parse_candidates(
            spec.candidates,
            None,
            _voucher_default_cost(spec.source),
            by_id,
        )

        if any(page is None for page, _, _, _ in parsed):
            if single_page:
                spec.allowed_pages = [None]
            elif sole_page_id is not None:
                spec.allowed_pages = [sole_page_id]

    valid_by_voucher = []
    unusable = []

    for spec in specs:
        valid = _usable_candidates(spec, by_id)
        if not valid:
            unusable.append(spec)
        valid_by_voucher.append(valid)

    if unusable:
        first = unusable[0]
        raise NoUsableExcerpt(
            first.index,
            first.target,
            first.form,
            first.source,
            [spec.index for spec in unusable],
        )

    total_cost, selection = _solve(valid_by_voucher, page_data)
    if selection is None:
        raise ExcerptConflict(len(specs), [page.page_id for page in page_data])

    assignments = []
    for spec, candidate in zip(specs, selection):
        assignments.append(
            Excerpt(
                spec.index,
                spec.target,
                spec.form,
                candidate.page.page_id,
                candidate.page.index,
                candidate.start,
                candidate.end,
                candidate.cost,
                candidate.page.raw[candidate.start:candidate.end],
                candidate.page,
            )
        )

    _final_verification(assignments)
    return ExcerptResult(assignments, total_cost)


batch_excerpts = batch_excerpt
excerpt_batch = batch_excerpt
select_excerpts = batch_excerpt
select_excerpt = batch_excerpt
select_excerpt_batch = batch_excerpt
batch_segments = batch_excerpt
select_segments = batch_excerpt
extract_excerpts = batch_excerpt
extract_segments = batch_excerpt

NoUsableExcerptError = NoUsableExcerpt
NoUsableSegment = NoUsableExcerpt
ExcerptAllocationConflict = ExcerptConflict
SegmentAllocationConflict = ExcerptConflict
