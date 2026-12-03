# -*- coding: utf-8 -*-
"""
EDN source loading for the reconciliation engine.

The ordinary :func:`edn_format.loads` reading of ``#inst "2024"`` yields a
``datetime.date(2024, 1, 1)`` (missing parts filled with the first day).
That behaviour is intentionally untouched and still used to parse the
structured EDN records.  This module additionally scans the raw source text
for every ``#inst "..."`` literal, keeps the original string and records its
line/column, so each receipt can be traced back to its own EDN original
location and the reconciliation never counts a fabricated first-day date.

Supported case EDN schema (all keys may use kebab-case or the short aliases
shown)::

    {:name "jia-yi"
     :receipts [ {:receipt-id "R1" :source-id "JIA" :venue "V1" :kind :original
                  :date #inst "2024"} ... ]
     :policy   {:windows [ [#inst "2024-01-01" #inst "2024-01-02"] ]
                :venues #{"V1"} :source-ids #{"JIA" "YI"}}
     :signs    [ {:sign-id "S1"
                  :window [#inst "2024-01-01" #inst "2024-01-01"]
                  :filter {:sources ["JIA" "YI"]} :quantity 1} ]
     :work-orders [ {:work-order-id "WO-JAN"
                     :segments [#inst "2024-01"]
                     :filter {:sources ["JIA" "YI"]}} ]}

A directory may instead contain ``case.edn`` or the four files
``receipts.edn`` / ``policy.edn`` / ``signs.edn`` / ``work-orders.edn``,
each holding a bare EDN vector/map of the corresponding section.
"""
from __future__ import absolute_import, division, print_function, unicode_literals

import datetime as _dt
import os
import re
from bisect import bisect_right

import edn_format
from edn_format import Keyword

from .reconcile import (
    Admission,
    Case,
    DataIssue,
    DayDomain,
    DateSpan,
    InvalidPreciseDate,
    Receipt,
    ScopeFilter,
    Sign,
    SourceLocation,
    WorkOrder,
    parse_precise_date,
)

__all__ = [
    "InstLiteral",
    "extract_inst_literals",
    "line_col_at",
    "nativeize",
    "load_case_text",
    "load_case_file",
    "load_case_dir",
    "load_case_paths",
]

_INST_TAG_RE = re.compile(r"#inst(?=[\s\"]|$)")
_KEY_RE_TEMPLATE = r":%s\b"


class InstLiteral(object):
    """A raw ``#inst "..."`` occurrence with its source position."""

    __slots__ = ("raw", "text", "offset", "end", "line", "column",
                 "file", "precise", "error")

    def __init__(self, raw, text, offset, end, line, column, file,
                 precise, error):
        self.raw = raw
        self.text = text
        self.offset = offset
        self.end = end
        self.line = line
        self.column = column
        self.file = file
        self.precise = precise
        self.error = error

    @property
    def location(self):
        return SourceLocation(self.file, self.line, self.column, self.offset)

    def __repr__(self):
        return "InstLiteral(%r @ %s:%d:%d)" % (self.raw, self.file, self.line, self.column)


def _line_starts(text):
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    return starts


def line_col_at(text, offset, line_starts=None):
    if line_starts is None:
        line_starts = _line_starts(text)
    line_index = bisect_right(line_starts, offset) - 1
    line = line_index + 1
    column = offset - line_starts[line_index] + 1
    return line, column


def _read_edn_string(text, quote_index):
    """Return (inner_content, closing_quote_index) for a string at quote."""
    index = quote_index + 1
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return text[quote_index + 1:index], index
        index += 1
    raise ValueError("unterminated EDN string at %d" % quote_index)


def extract_inst_literals(text, file=None, base_offset=0):
    """Find every ``#inst "..."`` literal; parse the three strict date forms."""
    line_starts = _line_starts(text)
    literals = []
    for match in _INST_TAG_RE.finditer(text):
        tag_end = match.end()
        index = tag_end
        length = len(text)
        while index < length and text[index] in " \t\r\n":
            index += 1
        if index >= length or text[index] != '"':
            continue
        try:
            inner, close_index = _read_edn_string(text, index)
        except ValueError:
            continue
        literal_start = match.start()
        global_offset = base_offset + literal_start
        line, column = line_col_at(text, literal_start, line_starts)
        precise = None
        error = None
        try:
            precise = parse_precise_date(inner)
        except InvalidPreciseDate as exc:
            error = str(exc)
        literals.append(InstLiteral(
            raw=inner,
            text=text[literal_start:close_index + 1],
            offset=global_offset,
            end=base_offset + close_index + 1,
            line=line,
            column=column,
            file=file,
            precise=precise,
            error=error,
        ))
    return literals


# ---------------------------------------------------------------------------
# Lightweight EDN form scanning (string/comment aware)
# ---------------------------------------------------------------------------

def _skip_separators(text, index):
    length = len(text)
    while index < length:
        char = text[index]
        if char in " \t\r\n,":
            index += 1
        elif char == ";":
            while index < length and text[index] != "\n":
                index += 1
        else:
            break
    return index


def _read_form_extent(text, index):
    """Return the end offset (exclusive) of one EDN form starting at index."""
    length = len(text)
    index = _skip_separators(text, index)
    if index >= length:
        return index
    char = text[index]
    if char == "#":
        # Tag or set/map namespace dispatch: read the tag token, then its form.
        cursor = index + 1
        if cursor < length and text[cursor] == "{":
            return _balanced_end(text, cursor) + 1
        while cursor < length and text[cursor] not in " \t\r\n,[]{}()\";#":
            cursor += 1
        cursor = _skip_separators(text, cursor)
        if cursor < length:
            return _read_form_extent(text, cursor)
        return cursor
    if char == '"':
        _, close = _read_edn_string(text, index)
        return close + 1
    if char in "[{(":
        return _balanced_end(text, index) + 1
    # Atom (keyword/symbol/number/true/false/nil/char).
    cursor = index
    while cursor < length and text[cursor] not in " \t\r\n,[]{}()\";":
        cursor += 1
    return cursor


def _balanced_end(text, open_index):
    """Given an opening bracket at open_index, return its matching close index."""
    opening = text[open_index]
    closing = {"[": "]", "{": "}", "(": ")"}[opening]
    depth = 0
    index = open_index
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            _, index = _read_edn_string(text, index)
            index += 1
            continue
        if char == ";":
            while index < length and text[index] != "\n":
                index += 1
            continue
        if char in "[{(":
            depth += 1
        elif char in "]})":
            depth -= 1
            if depth == 0:
                if char != closing:
                    raise ValueError("mismatched bracket at %d" % index)
                return index
        index += 1
    raise ValueError("unbalanced EDN collection starting at %d" % open_index)


def enumerate_child_forms(text, open_index):
    """Yield ``(start, end, slice)`` for immediate children of a collection."""
    close_index = _balanced_end(text, open_index)
    index = open_index + 1
    while index < close_index:
        index = _skip_separators(text, index)
        if index >= close_index:
            break
        end = _read_form_extent(text, index)
        if end <= index:
            break
        yield index, end, text[index:end]
        index = end


def find_key_collection(text, key):
    """Find ``:key`` and return the open-bracket index of its value collection."""
    pattern = re.compile(_KEY_RE_TEMPLATE % re.escape(key) + r"(?=[\s\[\{#])")
    match = pattern.search(text)
    if not match:
        return None
    index = _skip_separators(text, match.end())
    if index >= len(text):
        return None
    if text[index] == "#" and index + 1 < len(text) and text[index + 1] == "{":
        return index + 1
    if text[index] in "[{(":
        return index
    return None


def top_level_collection_open(text):
    index = _skip_separators(text, 0)
    if index < len(text) and text[index] == "#" and index + 1 < len(text) \
            and text[index + 1] == "{":
        return index + 1
    if index < len(text) and text[index] in "[{(":
        return index
    return None


# ---------------------------------------------------------------------------
# Native conversion and field helpers
# ---------------------------------------------------------------------------

def nativeize(value):
    if isinstance(value, Keyword):
        return value.name
    if isinstance(value, edn_format.ImmutableDict):
        return {nativeize(key): nativeize(val) for key, val in value.items()}
    if isinstance(value, edn_format.ImmutableList):
        return [nativeize(item) for item in value]
    if isinstance(value, tuple):
        return [nativeize(item) for item in value]
    if isinstance(value, frozenset):
        return [nativeize(item) for item in sorted(value, key=lambda x: str(x))]
    if isinstance(value, set):
        return [nativeize(item) for item in sorted(value, key=lambda x: str(x))]
    # Keep datetime.date/datetime objects: the legacy reader fills missing
    # month/day to the first, so range resolution must pair these nodes with
    # the raw #inst literals to recover the original precision.
    return value


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _first_key(obj, names):
    if not isinstance(obj, dict):
        return None
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
    return None


def _string_set(value):
    if value is None:
        return None
    items = _as_list(value)
    result = set()
    for item in items:
        if isinstance(item, Keyword):
            result.add(item.name)
        elif item is not None:
            result.add(str(item))
    return frozenset(result)


def _precise_from_node(node, inst_iter):
    """Resolve one date-ish node to a PreciseDate, consuming raw insts in order."""
    if isinstance(node, str):
        return parse_precise_date(node)
    if isinstance(node, (_dt.date, _dt.datetime)):
        try:
            literal_precise = next(inst_iter)
            if literal_precise is not None:
                return literal_precise
        except StopIteration:
            pass
        # Legacy coercion without a matching raw literal: recover day precision
        # from the ISO date (year/month literals always have a raw literal).
        return parse_precise_date(node.isoformat()[:10])
    return None


def _domain_from_spec(spec, insts):
    """Build a DayDomain from a window/segment spec and its raw inst literals."""
    precise_list = [lit.precise for lit in insts if lit.precise is not None]
    inst_iter = iter(precise_list)

    def resolve(node):
        if node is None:
            return DayDomain.empty()
        if isinstance(node, str):
            return DayDomain.of_span(parse_precise_date(node).span)
        if isinstance(node, (_dt.date, _dt.datetime)):
            precise = _precise_from_node(node, inst_iter)
            return DayDomain.of_span(precise.span)
        if isinstance(node, (list, tuple)):
            if len(node) == 2 and _is_dateish(node[0]) and _is_dateish(node[1]):
                start = _precise_from_node(node[0], inst_iter)
                end = _precise_from_node(node[1], inst_iter)
                return DayDomain.of_span(DateSpan(start.start_ord, end.end_ord))
            return DayDomain(merge_spans_safe(
                [span for child in node for span in resolve(child).spans]))
        return DayDomain.empty()

    return resolve(spec)


def _is_dateish(node):
    return isinstance(node, (str, _dt.date, _dt.datetime))


def merge_spans_safe(spans):
    from .reconcile import merge_spans
    return merge_spans(spans)


def _filter_from_obj(obj):
    filter_obj = _first_key(obj, ("filter", "scope", "筛选"))
    sources = None
    venues = None
    if isinstance(filter_obj, dict):
        sources = _string_set(_first_key(
            filter_obj, ("sources", "source-ids", "source_ids", "originals",
                         "原件", "原件号")))
        venues = _string_set(_first_key(
            filter_obj, ("venues", "venue", "sites", "场地", "场地组")))
    if sources is None:
        sources = _string_set(_first_key(
            obj, ("sources", "source-ids", "source_ids", "originals", "原件")))
    if venues is None:
        venues = _string_set(_first_key(
            obj, ("venues", "venue", "sites", "场地")))
    return ScopeFilter(source_ids=sources, venues=venues)


# ---------------------------------------------------------------------------
# Section loading
# ---------------------------------------------------------------------------

def _record_slices(text, key=None):
    """Return list of (global_start, global_end, slice_text) for record maps."""
    if key is not None:
        open_index = find_key_collection(text, key)
        if open_index is None:
            return []
    else:
        open_index = top_level_collection_open(text)
        if open_index is None:
            return []
    return list(enumerate_child_forms(text, open_index))


def _location_for_inst(literal, file_name):
    return SourceLocation(file_name, literal.line, literal.column, literal.offset)


def _load_receipts(text, file_name, issues):
    receipts = []
    slices = _record_slices(text, "receipts")
    if not slices:
        # Bare receipts vector at top level.
        slices = _record_slices(text, None)
    for ordinal, (start, end, slice_text) in enumerate(slices):
        try:
            obj = nativeize(edn_format.loads(slice_text))
        except Exception as exc:  # pragma: no cover - defensive
            issues.append(DataIssue("edn-parse", "收据记录解析失败: %s" % exc,
                                    None, slice_text[:80]))
            continue
        if not isinstance(obj, dict):
            continue
        # Extract raw inst literals with global offsets for source locations.
        global_insts = [lit for lit in extract_inst_literals(text, file_name)
                        if start <= lit.offset < end]
        date_node = _first_key(obj, ("date", "inst", "arrival-date", "到货日", "日期"))
        raw_lit = None
        for lit in global_insts:
            if lit.precise is not None:
                raw_lit = lit
                break
        if raw_lit is None and isinstance(date_node, str):
            try:
                precise = parse_precise_date(date_node)
            except InvalidPreciseDate as exc:
                issues.append(DataIssue("bad-inst", str(exc), None, date_node))
                continue
            receipt = Receipt(
                receipt_id=str(_first_key(obj, ("receipt-id", "id", "收据号"))
                               or "R-%d" % (ordinal + 1)),
                source_id=str(_first_key(obj, ("source-id", "source", "doc-no",
                                               "original", "原件号", "原件"))
                              or "UNKNOWN-%d" % (ordinal + 1)),
                raw_date=precise.raw, precise=precise, location=None,
                venue=_opt_str(_first_key(obj, ("venue", "site", "location", "场地"))),
                kind=_opt_str(_first_key(obj, ("kind", "type", "类别"))),
                source_file=file_name)
            receipts.append(receipt)
            continue
        if raw_lit is None:
            bad = next((lit for lit in global_insts if lit.error), None)
            if bad is not None:
                issues.append(DataIssue("bad-inst", bad.error,
                                        bad.location, bad.raw))
            else:
                issues.append(DataIssue(
                    "missing-date",
                    "收据 %s 缺少可识别的 #inst 日期，未按首日补造"
                    % _first_key(obj, ("receipt-id", "id")),
                    None, None))
            continue
        receipt = Receipt(
            receipt_id=str(_first_key(obj, ("receipt-id", "id", "收据号"))
                           or "R-%d" % (ordinal + 1)),
            source_id=str(_first_key(obj, ("source-id", "source", "doc-no",
                                           "original", "原件号", "原件"))
                          or "UNKNOWN-%d" % (ordinal + 1)),
            raw_date=raw_lit.raw, precise=raw_lit.precise,
            location=_location_for_inst(raw_lit, file_name),
            venue=_opt_str(_first_key(obj, ("venue", "site", "location", "场地"))),
            kind=_opt_str(_first_key(obj, ("kind", "type", "类别"))),
            source_file=file_name)
        receipts.append(receipt)
    return receipts


def _opt_str(value):
    if value is None:
        return None
    if isinstance(value, Keyword):
        return value.name
    return str(value)


def _load_signs(text, file_name, issues):
    signs = []
    slices = _record_slices(text, "signs")
    if not slices:
        slices = _record_slices(text, None)
    for ordinal, (start, end, slice_text) in enumerate(slices):
        try:
            obj = nativeize(edn_format.loads(slice_text))
        except Exception as exc:  # pragma: no cover
            issues.append(DataIssue("edn-parse", "签记录解析失败: %s" % exc))
            continue
        if not isinstance(obj, dict):
            continue
        global_insts = [lit for lit in extract_inst_literals(text, file_name)
                        if start <= lit.offset < end]
        window_node = _first_key(obj, ("window", "range", "date-range", "窗口", "日期范围"))
        try:
            window = _domain_from_spec(window_node, global_insts)
        except InvalidPreciseDate as exc:
            issues.append(DataIssue("bad-window", str(exc)))
            continue
        quantity = _first_key(obj, ("quantity", "qty", "count", "total", "签收总量", "数量"))
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            issues.append(DataIssue("bad-quantity",
                                    "签 %s 的签收总量不是整数: %r"
                                    % (_first_key(obj, ("sign-id", "id")), quantity)))
            continue
        sign_id = str(_first_key(obj, ("sign-id", "id", "签号")) or "S-%d" % (ordinal + 1))
        loc_lit = global_insts[0] if global_insts else None
        signs.append(Sign(
            sign_id=sign_id, window=window, scope=_filter_from_obj(obj),
            quantity=quantity,
            location=loc_lit.location if loc_lit else None,
            raw_window=slice_text.strip()))
    return signs


def _load_work_orders(text, file_name, issues):
    orders = []
    slices = _record_slices(text, "work-orders")
    if not slices:
        slices = _record_slices(text, "work_orders")
    if not slices:
        slices = _record_slices(text, None)
    for ordinal, (start, end, slice_text) in enumerate(slices):
        try:
            obj = nativeize(edn_format.loads(slice_text))
        except Exception as exc:  # pragma: no cover
            issues.append(DataIssue("edn-parse", "工单解析失败: %s" % exc))
            continue
        if not isinstance(obj, dict):
            continue
        global_insts = [lit for lit in extract_inst_literals(text, file_name)
                        if start <= lit.offset < end]
        segment_node = _first_key(obj, ("segments", "window", "windows", "range",
                                       "日段", "日期段"))
        domain = _domain_from_spec(segment_node, global_insts)
        order_id = str(_first_key(obj, ("work-order-id", "id", "工单", "工单号"))
                       or "WO-%d" % (ordinal + 1))
        orders.append(WorkOrder(work_order_id=order_id, segments=domain,
                                scope=_filter_from_obj(obj)))
    return orders


def _load_policy(text, file_name, issues):
    open_index = find_key_collection(text, "policy")
    if open_index is None:
        open_index = find_key_collection(text, "admission")
    if open_index is None:
        # A standalone policy section file is itself the policy map.
        open_index = top_level_collection_open(text)
    if open_index is None:
        return None
    # The policy value is a map; parse just that form.
    form_end = _balanced_end(text, open_index) + 1
    policy_text = text[open_index:form_end]
    try:
        obj = nativeize(edn_format.loads(policy_text))
    except Exception as exc:
        issues.append(DataIssue("edn-parse", "policy 解析失败: %s" % exc))
        return None
    if not isinstance(obj, dict):
        return None
    insts = extract_inst_literals(policy_text, file_name)
    windows_node = _first_key(obj, ("windows", "calendar-windows", "日历窗", "窗口"))
    windows = _domain_from_spec(windows_node, insts) if windows_node is not None else None
    venues = _string_set(_first_key(obj, ("venues", "venue", "sites", "场地")))
    source_ids = _string_set(_first_key(
        obj, ("source-ids", "source_ids", "sources", "originals", "原件号", "原件")))
    return Admission(windows=windows if windows and not windows.is_empty else windows,
                     venues=venues, source_ids=source_ids)


def _detect_bare_section(whole):
    """Identify a standalone section file (bare vector/map) by its keys."""
    if isinstance(whole, dict):
        keys = set(whole.keys())
        if {"windows", "calendar-windows", "venues", "source-ids",
                "source_ids"} & keys:
            return "policy"
        return None
    if isinstance(whole, list) and whole and isinstance(whole[0], dict):
        first_keys = set(whole[0].keys())
        if "work-order-id" in first_keys or "work_orders" in first_keys \
                or ("segments" in first_keys and "filter" in first_keys):
            return "work-orders"
        if "sign-id" in first_keys or ("quantity" in first_keys
                                        and "window" in first_keys):
            return "signs"
        if "receipt-id" in first_keys or "source-id" in first_keys \
                or "date" in first_keys:
            return "receipts"
    return None


def load_case_text(text, source_name="<edn>"):
    """Load a complete case EDN document, a case map, or one bare section."""
    issues = []
    # Audit every raw inst in the document, including malformed ones.
    for lit in extract_inst_literals(text, source_name):
        if lit.error is not None:
            issues.append(DataIssue("bad-inst", lit.error, lit.location, lit.raw))

    try:
        whole = nativeize(edn_format.loads(text))
    except Exception as exc:
        # A single illegal #inst (e.g. 2023-02-29) makes the legacy reader
        # raise; the raw scanner and per-record slicing still recover the rest.
        whole = None
        issues.append(DataIssue("edn-parse",
                                "整文档 EDN 读取失败，改用原文分条扫描：%s" % exc))

    case_keys = ("receipts", "signs", "work-orders", "work_orders",
                 "policy", "admission", "name")
    is_case_map = isinstance(whole, dict) and any(
        key in whole for key in case_keys)
    if not is_case_map and whole is None:
        is_case_map = any(find_key_collection(text, key) is not None
                          for key in ("receipts", "signs", "work-orders",
                                      "work_orders", "policy", "admission"))

    if is_case_map:
        name = str(whole.get("name") or source_name) if isinstance(whole, dict) \
            else source_name
        receipts = _load_receipts(text, source_name, issues)
        signs = _load_signs(text, source_name, issues)
        work_orders = _load_work_orders(text, source_name, issues)
        admission = _load_policy(text, source_name, issues)
        return Case(name=name, receipts=receipts, signs=signs,
                    work_orders=work_orders, admission=admission, issues=issues)

    section = _detect_bare_section(whole) if whole is not None else None
    if section == "signs":
        return Case(name=source_name, signs=_load_signs(text, source_name, issues),
                    issues=issues)
    if section == "work-orders":
        return Case(name=source_name,
                    work_orders=_load_work_orders(text, source_name, issues),
                    issues=issues)
    if section == "policy":
        return Case(name=source_name, admission=_load_policy(text, source_name, issues),
                    issues=issues)
    # Default: a bare vector of receipt records (or unparseable text scanned
    # record-wise as receipts).
    return Case(name=source_name,
                receipts=_load_receipts(text, source_name, issues), issues=issues)


def load_case_file(path):
    path = os.path.abspath(str(path))
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    return load_case_text(text, source_name=path)


def load_case_dir(directory):
    directory = os.path.abspath(str(directory))
    case_path = os.path.join(directory, "case.edn")
    if os.path.isfile(case_path):
        return load_case_file(case_path)
    return load_case_paths(
        receipts=os.path.join(directory, "receipts.edn"),
        policy=os.path.join(directory, "policy.edn"),
        signs=os.path.join(directory, "signs.edn"),
        work_orders=os.path.join(directory, "work-orders.edn"),
        name=os.path.basename(directory),
    )


def load_case_paths(receipts=None, policy=None, signs=None, work_orders=None,
                    name="<case>"):
    """Assemble a :class:`Case` from separate EDN section files."""
    issues = []
    case = Case(name=name, issues=issues)
    if receipts and os.path.isfile(receipts):
        case.receipts = _load_section_file(receipts, _load_receipts, issues)
    if signs and os.path.isfile(signs):
        case.signs = _load_section_file(signs, _load_signs, issues)
    if work_orders and os.path.isfile(work_orders):
        case.work_orders = _load_section_file(work_orders, _load_work_orders, issues)
    if policy and os.path.isfile(policy):
        with open(policy, "r", encoding="utf-8") as handle:
            policy_text = handle.read()
        case.admission = _load_policy(policy_text, os.path.abspath(policy), issues)
    return case


def _load_section_file(path, loader, issues):
    path = os.path.abspath(path)
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    return loader(text, path, issues)
