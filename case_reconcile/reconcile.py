#!/usr/bin/env python3
"""纸质故障票 × tblib Traceback 原件 的最大装订对账引擎。

规则来源（工单说明）：
- 文本票用 ``tblib.Traceback.from_string(text, strict=票上记录的 strict)`` 的真实规则读帧链；
- 结构化原件按 ``tblib.Traceback.from_dict(as_dict)`` 可读结构取帧链；
- 相配键为顺序一致的帧列表，每帧比较 实际代码文件名(co_filename)、方法名(co_name)、tb_lineno；
  纸面帧未打印 ``, in <方法名>`` 时该帧不核方法名（co_name is None）；
- ``f_lineno``、模块名、局部值只留原件可查，绝不参与补证；
- 读不出任一帧（from_string 抛错或 0 帧）的票记为不可读，不参加配对；
- 每个原件/纸票最多用一次；只在同一班(shift)且原件采集机台在票的允许机台列表内才成边；
- 求最大基数匹配（能装订最多纸票），并给出：
  * 按工单纸票次序、原号字典序（未配排在一切原号之后）的唯一规范最大示例；
  * 所有最大装订单都成立的固定边；
  * 每票可参与的原件候选，以及是否存在一份同样大的装订单让该票未配；
  * 对指定非固定边给出包含/不包含该边的两份同样大清单；
  * 按 (机台, 投影) 归组的可能范围与计数（不把等价对展开成边表）。

仅依赖标准库；tblib 优先使用环境中已安装的版本，否则回退到本仓库 ../src。
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import json
import os
import re
import sys
from collections import defaultdict
from typing import Any, Iterable

sys.setrecursionlimit(100_000)

_HERE = os.path.dirname(os.path.abspath(__file__))
_WORKSPACE = os.path.dirname(_HERE)
_SRC = os.path.join(_WORKSPACE, "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

try:
    import tblib  # noqa: E402
    from tblib import Traceback, TracebackParseError  # noqa: E402
    TBLIB_VERSION = getattr(tblib, "__version__", "unknown")
except Exception as exc:  # pragma: no cover - 环境兜底
    Traceback = None  # type: ignore[assignment]
    TracebackParseError = Exception  # type: ignore[assignment,misc]
    TBLIB_VERSION = f"unavailable ({exc!r})"


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class FrameKey:
    """一帧的相配投影。method 为 None 表示纸面没写方法名（该帧免核方法）。"""

    filename: str
    lineno: int
    method: str | None

    def as_list(self) -> list[Any]:
        return [self.filename, self.lineno, self.method]


@dataclasses.dataclass
class Ticket:
    tid: str
    order: int
    text: str
    strict: bool
    machines: tuple[str, ...]
    shift: str | None
    product: str | None = None
    frames: list[FrameKey] | None = None
    parse_error: str | None = None

    @property
    def readable(self) -> bool:
        return self.frames is not None and len(self.frames) > 0


@dataclasses.dataclass
class Original:
    oid: str
    machine: str
    shift: str | None
    frames: list[FrameKey]
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)


# ---------------------------------------------------------------------------
# 自然排序（原号可能是 A/B、001/002、YH-12 等）
# ---------------------------------------------------------------------------

_NUM_SPLIT = re.compile(r"(\d+)")


def natural_key(value: Any) -> tuple[Any, ...]:
    text = str(value)
    parts: list[Any] = []
    for chunk in _NUM_SPLIT.split(text):
        if chunk.isdigit():
            parts.append((1, int(chunk)))
        elif chunk != "":
            parts.append((0, chunk.casefold()))
    return tuple(parts)


def sorted_ids(ids: Iterable[str]) -> list[str]:
    return sorted(ids, key=natural_key)


def id_range(ids: Iterable[str]) -> dict[str, Any]:
    items = sorted_ids(ids)
    if not items:
        return {"count": 0, "min": None, "max": None, "members": []}
    return {
        "count": len(items),
        "min": items[0],
        "max": items[-1],
        "members": items,
    }


# ---------------------------------------------------------------------------
# 用真实 tblib 规则取帧链
# ---------------------------------------------------------------------------

def frames_from_text(text: str, strict: bool) -> list[FrameKey]:
    """调用 ``tblib.Traceback.from_string`` 并沿 tb_next 取比较用帧键。

    严格/非严格的中断、头部等待、缩进忽略等行为完全由 tblib 3.2.2 实现，
    这里只读取它产出的 Traceback 链上的 co_filename / co_name / tb_lineno。
    """
    if Traceback is None:
        raise RuntimeError("tblib 不可用，无法按真实规则读文本")
    tb = Traceback.from_string(text, strict=strict)
    frames: list[FrameKey] = []
    node: Any = tb
    while node is not None:
        code = node.tb_frame.f_code
        name = code.co_name
        frames.append(
            FrameKey(
                filename=str(code.co_filename),
                lineno=int(node.tb_lineno),
                method=None if name is None else str(name),
            )
        )
        node = node.tb_next
    return frames


def frames_from_dict(dct: dict[str, Any]) -> list[FrameKey]:
    """调用 ``tblib.Traceback.from_dict`` 并沿链取帧键（用 tb_lineno，非 f_lineno）。"""
    if Traceback is None:
        raise RuntimeError("tblib 不可用，无法读结构化件")
    tb = Traceback.from_dict(dct)
    frames: list[FrameKey] = []
    node: Any = tb
    while node is not None:
        code = node.tb_frame.f_code
        frames.append(
            FrameKey(
                filename=str(code.co_filename),
                lineno=int(node.tb_lineno),
                method=str(code.co_name) if code.co_name is not None else None,
            )
        )
        node = node.tb_next
    return frames


# ---------------------------------------------------------------------------
# 兼容判定
# ---------------------------------------------------------------------------

def frames_match(paper: list[FrameKey], ledger: list[FrameKey]) -> bool:
    """顺序一致的帧列表：等长且逐帧比较文件名、tb_lineno；纸面缺方法名则免核。"""
    if len(paper) != len(ledger):
        return False
    for paper_frame, ledger_frame in zip(paper, ledger):
        if paper_frame.filename != ledger_frame.filename:
            return False
        if paper_frame.lineno != ledger_frame.lineno:
            return False
        if paper_frame.method is not None and paper_frame.method != ledger_frame.method:
            return False
    return True


def machine_shift_ok(ticket: Ticket, original: Original) -> bool:
    if original.machine not in ticket.machines:
        return False
    if ticket.shift is not None and original.shift is not None and ticket.shift != original.shift:
        return False
    return True


def build_edges(
    tickets: list[Ticket], originals: list[Original]
) -> dict[str, list[str]]:
    """返回 ticket_id -> 兼容 original_id 列表（已排序）。仅含可读票。"""
    adj: dict[str, list[str]] = {t.tid: [] for t in tickets if t.readable}
    for ticket in tickets:
        if not ticket.readable:
            continue
        for original in originals:
            if not machine_shift_ok(ticket, original):
                continue
            if frames_match(ticket.frames or [], original.frames):  # type: ignore[arg-type]
                adj[ticket.tid].append(original.oid)
        adj[ticket.tid] = sorted_ids(adj[ticket.tid])
    return adj


# ---------------------------------------------------------------------------
# 最大匹配（Hopcroft–Karp）与可行性分析
# ---------------------------------------------------------------------------

class MatchingEngine:
    def __init__(
        self,
        tickets: list[Ticket],
        originals: list[Original],
        adj: dict[str, list[str]],
    ) -> None:
        self.tickets = tickets
        self.originals = originals
        self.adj = adj
        self.ticket_ids = [t.tid for t in sorted(tickets, key=lambda t: t.order)]
        self.original_ids = sorted_ids(o.oid for o in originals)
        self._oid_index = {oid: i for i, oid in enumerate(self.original_ids)}
        self._hk_cache: dict[tuple[Any, ...], int] = {}
        self._size_cache: dict[tuple[Any, ...], int] = {}

    def _neighbors(
        self,
        tid: str,
        drop_right: set[str] | None,
        drop_edge: tuple[str, str] | None,
    ) -> list[str]:
        result = []
        for oid in self.adj.get(tid, []):
            if drop_right and oid in drop_right:
                continue
            if drop_edge and drop_edge == (tid, oid):
                continue
            result.append(oid)
        return result

    def max_size(
        self,
        drop_left: set[str] | None = None,
        drop_right: set[str] | None = None,
        drop_edge: tuple[str, str] | None = None,
        return_matching: bool = False,
    ) -> int | dict[str, str]:
        """Hopcroft–Karp 求最大基数。drop_* 用于可行性/固定边分析。"""
        if not return_matching:
            cache_key = (
                frozenset(drop_left or ()),
                frozenset(drop_right or ()),
                drop_edge,
            )
            cached = self._size_cache.get(cache_key)
            if cached is not None:
                return cached
        left = [tid for tid in self.ticket_ids if not (drop_left and tid in drop_left)]
        right = [oid for oid in self.original_ids if not (drop_right and oid in drop_right)]
        right_index = {oid: i for i, oid in enumerate(right)}

        pair_u: dict[str, str | None] = {tid: None for tid in left}
        pair_v: dict[str, str | None] = {oid: None for oid in right}
        dist: dict[str, int] = {}

        def bfs() -> bool:
            queue: list[str] = []
            for tid in left:
                if pair_u[tid] is None:
                    dist[tid] = 0
                    queue.append(tid)
                else:
                    dist[tid] = -1
            found_free_right = False
            head = 0
            while head < len(queue):
                tid = queue[head]
                head += 1
                for oid in self._neighbors(tid, drop_right, drop_edge):
                    if oid not in right_index:
                        continue
                    matched_tid = pair_v[oid]
                    if matched_tid is None:
                        found_free_right = True
                    elif dist.get(matched_tid, -1) == -1:
                        dist[matched_tid] = dist[tid] + 1
                        queue.append(matched_tid)
            return found_free_right

        def dfs(tid: str) -> bool:
            for oid in self._neighbors(tid, drop_right, drop_edge):
                if oid not in right_index:
                    continue
                matched_tid = pair_v[oid]
                if matched_tid is None or (
                    dist.get(matched_tid, -1) == dist[tid] + 1 and dfs(matched_tid)
                ):
                    pair_u[tid] = oid
                    pair_v[oid] = tid
                    return True
            dist[tid] = -1
            return False

        size = 0
        while bfs():
            for tid in left:
                if pair_u[tid] is None and dfs(tid):
                    size += 1

        if return_matching:
            return {tid: oid for tid, oid in pair_u.items() if oid is not None}
        if not return_matching:
            self._size_cache[cache_key] = size
        return size

    def maximum_matching(self) -> dict[str, str]:
        result = self.max_size(return_matching=True)
        assert isinstance(result, dict)
        return result

    def global_max(self) -> int:
        key = ("global",)
        if key not in self._hk_cache:
            self._hk_cache[key] = int(self.max_size())
        return self._hk_cache[key]

    def fixed_edges(self, base_matching: dict[str, str], k: int) -> list[tuple[str, str]]:
        """所有最大匹配都包含的边 = 基线匹配中删除后最大规模下降的边。"""
        fixed: list[tuple[str, str]] = []
        for tid, oid in sorted(base_matching.items(), key=lambda kv: (self.ticket_order(kv[0]), natural_key(kv[1]))):
            size_without = int(self.max_size(drop_edge=(tid, oid)))
            if size_without < k:
                fixed.append((tid, oid))
        return fixed

    def ticket_can_be_unmatched(self, tid: str, k: int) -> bool:
        """是否存在一份规模同为 k 的装订单让该票未配。"""
        return int(self.max_size(drop_left={tid})) == k

    def canonical_example(self, k: int) -> list[dict[str, Any]]:
        """按工单纸票次序、原号自然序（未配=无穷大）逐位选最小可行 outcome。"""
        committed: dict[str, str] = {}
        used_right: set[str] = set()
        assignments: list[dict[str, Any]] = []

        for tid in self.ticket_ids:
            candidates = self.adj.get(tid, [])
            chosen: tuple[str | None, int] | None = None
            for oid in candidates:
                if oid in used_right:
                    continue
                rest_size = int(
                    self.max_size(
                        drop_left=set(committed) | {tid},
                        drop_right=used_right | {oid},
                    )
                )
                if len(committed) + 1 + rest_size == k:
                    chosen = (oid,)
                    break
            if chosen is None:
                rest_size = int(
                    self.max_size(
                        drop_left=set(committed) | {tid},
                        drop_right=set(used_right),
                    )
                )
                if len(committed) + rest_size == k:
                    assignments.append({"ticket": tid, "original": None})
                    continue
                # 理论上不会发生（k 来自全局最大匹配）；保守记录未配
                assignments.append({"ticket": tid, "original": None})
                continue
            oid = chosen[0]
            committed[tid] = oid
            used_right.add(oid)
            assignments.append({"ticket": tid, "original": oid})
        return assignments

    def edge_dual_lists(
        self, tid: str, oid: str, k: int
    ) -> dict[str, Any]:
        """对一条边给出包含它 / 不包含它的清单及各自能达到的规模。

        对“请核的非固定边”，两份清单规模都应为 k。对固定边，不含它的清单规模
        必然小于 k；对从未进入最大匹配的候选边，包含它的清单规模小于 k。
        """
        containing: dict[str, str] = {}
        contains_possible = False
        if oid in self.adj.get(tid, []):
            rest = self.max_size(
                drop_left={tid}, drop_right={oid}, return_matching=True
            )
            assert isinstance(rest, dict)
            if 1 + len(rest) == k:
                containing = {tid: oid}
                containing.update(rest)
                contains_possible = True
        excluding = self.max_size(drop_edge=(tid, oid), return_matching=True)
        assert isinstance(excluding, dict)
        excluding_sorted = dict(
            sorted(excluding.items(), key=lambda kv: self.ticket_order(kv[0]))
        )
        containing_sorted = dict(
            sorted(containing.items(), key=lambda kv: self.ticket_order(kv[0]))
        )
        return {
            "contains": containing_sorted,
            "excludes": excluding_sorted,
            "contains_size": len(containing_sorted),
            "excludes_size": len(excluding_sorted),
            "contains_is_max": contains_possible,
            "excludes_is_max": len(excluding_sorted) == k,
        }

    def ticket_order(self, tid: str) -> int:
        for t in self.tickets:
            if t.tid == tid:
                return t.order
        return 1 << 30


# ---------------------------------------------------------------------------
# 归组：(机台, 投影) 范围与计数
# ---------------------------------------------------------------------------

def projection_signature(frames: list[FrameKey]) -> str:
    return " | ".join(
        f"{f.filename}#{f.lineno}#{f.method if f.method is not None else '<未写方法>'}"
        for f in frames
    )


def build_groups(
    tickets: list[Ticket],
    originals: list[Original],
    adj: dict[str, list[str]],
) -> list[dict[str, Any]]:
    """按 (班, 机台, 帧投影) 归组原件，并统计可归入该组的票。

    班是相配的硬分区（不同班不相配），故归组键含 shift；若数据没有班字段，
    shift=None，退化为题面要求的 (机台, 投影) 归组。

    原件组以结构化件的完整投影（含方法名）为准；票若纸面缺方法名，
    其兼容边可能落到多个方法变体组，故票号范围按“与该组有兼容边”统计。
    """
    groups: dict[tuple[Any, str, str], dict[str, Any]] = {}

    def group(shift: str | None, machine: str, sig: str) -> dict[str, Any]:
        key = (shift, machine, sig)
        if key not in groups:
            groups[key] = {
                "shift": shift,
                "machine": machine,
                "projection": sig,
                "originals": [],
                "tickets": set(),
                "ticket_projection": set(),
            }
        return groups[key]

    oid_to_original = {o.oid: o for o in originals}
    for original in originals:
        sig = projection_signature(original.frames)
        g = group(original.shift, original.machine, sig)
        g["originals"].append(original.oid)

    for ticket in tickets:
        if not ticket.readable:
            continue
        t_sig = projection_signature(ticket.frames or [])
        for oid in adj.get(ticket.tid, []):
            original = oid_to_original[oid]
            sig = projection_signature(original.frames)
            g = group(original.shift, original.machine, sig)
            g["tickets"].add(ticket.tid)
            g["ticket_projection"].add(t_sig)

    result = []
    for (shift, machine, sig), g in sorted(
        groups.items(),
        key=lambda kv: (
            natural_key(kv[0][0] if kv[0][0] is not None else ""),
            natural_key(kv[0][1]),
            kv[0][2],
        ),
    ):
        original_range = id_range(g["originals"])
        ticket_range = id_range(list(g["tickets"]))
        result.append(
            {
                "shift": shift,
                "machine": machine,
                "projection": sig,
                "original_count": original_range["count"],
                "original_range": {k: original_range[k] for k in ("min", "max", "count")},
                "original_members": original_range["members"],
                "ticket_count": ticket_range["count"],
                "ticket_range": {k: ticket_range[k] for k in ("min", "max", "count")},
                "ticket_members": ticket_range["members"],
                "paper_projections": sorted(g["ticket_projection"]),
            }
        )
    return result


# ---------------------------------------------------------------------------
# 装载器：兼容 GSB 工单常见的中英文字段与多种文件布局
# ---------------------------------------------------------------------------

TICKET_ID_KEYS = ("tid", "ticket_id", "ticket_no", "ticket_number", "id", "no", "号", "票号", "纸票号", "纸票编号", "ticket")
TICKET_TEXT_KEYS = ("text", "full_text", "fulltext", "content", "traceback_text", "traceback", "全文", "正文", "故障全文", "纸票全文")
TICKET_PRODUCT_KEYS = ("product", "product_no", "product_code", "product_id", "sku", "品号", "产品号", "物料号")
TICKET_MACHINE_KEYS = ("machines", "allowed_machines", "machine_list", "machine_allowlist", "allowed_machine", "允许机台", "允许的机台列表", "机台列表", "可来自机台", "可配机台")
TICKET_STRICT_KEYS = ("strict", "strict_mode", "strict_parse", "严格", "严格模式", "strict_setting")
SHIFT_KEYS = ("shift", "shift_id", "shift_name", "班", "班次", "班别", "班组", "work_shift")
ORDER_KEYS = ("order", "seq", "sequence", "index", "sort", "工单次序", "次序", "顺序", "work_order_index")
ORIG_ID_KEYS = ("oid", "original_id", "orig_id", "ledger_id", "id", "原号", "原件号", "编号", "台账号", "原编号", "key", "name")
ORIG_MACHINE_KEYS = ("machine", "collect_machine", "machine_id", "machine_name", "source_machine", "采集机台", "机台", "采集机台号", "来源机台")
DICT_PAYLOAD_KEYS = ("traceback", "as_dict", "to_dict", "traceback_dict", "dict", "data", "payload", "tb", "结构")


def _first_key(record: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    lowered = {str(k).casefold(): v for k, v in record.items()}
    for key in keys:
        if key.casefold() in lowered and lowered[key.casefold()] is not None:
            return lowered[key.casefold()]
    return None


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[、,，;/\s]+", value) if part.strip()]
    return [str(value)]


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y", "是", "严格", "t"):
        return True
    if text in ("false", "0", "no", "n", "否", "非严格", "f"):
        return False
    return default


def _read_json_or_jsonl(path: str) -> list[Any]:
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    stripped = text.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            loaded = json.loads(text)
            return loaded if isinstance(loaded, list) else [loaded]
        except json.JSONDecodeError:
            pass
    records: list[Any] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        records.append(json.loads(line))
    return records


def _extract_dict_payload(record: dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(record, dict) and "tb_frame" in record and "tb_lineno" in record:
        return record
    for key in DICT_PAYLOAD_KEYS:
        payload = record.get(key)
        if isinstance(payload, dict) and "tb_frame" in payload:
            return payload
    return None


def load_tickets_from_records(records: list[Any], order_hint: list[str] | None = None) -> list[Ticket]:
    tickets: list[Ticket] = []
    for index, record in enumerate(records):
        if isinstance(record, str):
            tid = str(index + 1)
            text = record
            meta: dict[str, Any] = {}
        elif isinstance(record, dict):
            tid_value = _first_key(record, TICKET_ID_KEYS)
            tid = str(tid_value) if tid_value is not None else str(index + 1)
            text_value = _first_key(record, TICKET_TEXT_KEYS)
            text = "" if text_value is None else str(text_value)
            meta = record
        else:
            continue
        order_value = _first_key(meta, ORDER_KEYS) if meta else None
        try:
            order = int(order_value) if order_value is not None else index
        except (TypeError, ValueError):
            order = index
        strict = _as_bool(_first_key(meta, TICKET_STRICT_KEYS), default=True) if meta else True
        machines = tuple(_as_list(_first_key(meta, TICKET_MACHINE_KEYS))) if meta else ()
        shift_value = _first_key(meta, SHIFT_KEYS) if meta else None
        shift = None if shift_value is None else str(shift_value)
        product_value = _first_key(meta, TICKET_PRODUCT_KEYS) if meta else None
        product = None if product_value is None else str(product_value)

        ticket = Ticket(
            tid=tid,
            order=order,
            text=text,
            strict=strict,
            machines=machines,
            shift=shift,
            product=product,
        )
        try:
            ticket.frames = frames_from_text(text, strict)
        except TracebackParseError as exc:
            ticket.parse_error = f"TracebackParseError: {exc}"
        except Exception as exc:  # 解析失败一律记为不可读，不猜帧
            ticket.parse_error = f"{type(exc).__name__}: {exc}"
        tickets.append(ticket)

    if order_hint:
        position = {tid: i for i, tid in enumerate(order_hint)}
        for ticket in tickets:
            if ticket.tid in position:
                ticket.order = position[ticket.tid]
    tickets.sort(key=lambda t: (t.order, natural_key(t.tid)))
    # 工单次序用于规范示例；若记录自带 order 与列表顺序冲突，以 order 字段为准（已设置）
    return tickets


def load_originals_from_records(records: list[Any]) -> list[Original]:
    originals: list[Original] = []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        payload = _extract_dict_payload(record)
        if payload is None:
            continue
        oid_value = _first_key(record, ORIG_ID_KEYS) or _first_key(payload, ORIG_ID_KEYS)
        oid = str(oid_value) if oid_value is not None else f"ORIG-{index + 1}"
        machine_value = _first_key(record, ORIG_MACHINE_KEYS)
        machine = str(machine_value) if machine_value is not None else ""
        shift_value = _first_key(record, SHIFT_KEYS)
        shift = None if shift_value is None else str(shift_value)
        try:
            frames = frames_from_dict(payload)
        except Exception as exc:
            raise ValueError(f"结构化原件 {oid} 的 from_dict 帧链不可读: {exc}") from exc
        originals.append(Original(oid=oid, machine=machine, shift=shift, frames=frames, raw=record))
    originals.sort(key=lambda o: natural_key(o.oid))
    return originals


_BUNDLE_TICKET_KEYS = ("tickets", "paper_tickets", "paper", "tickets_paper", "纸票", "纸质票", "故障票", "票")
_BUNDLE_ORIG_KEYS = ("originals", "ledger", "structured_originals", "tracebacks", "as_dicts", "原件", "结构化原件", "台账", "台账原件")
_BUNDLE_ORDER_KEYS = ("work_order", "order", "ticket_order", "工单", "工单次序", "纸票次序")
_BUNDLE_CHECK_KEYS = ("check_edge", "requested_edge", "verify_edge", "请核边", "请核配对", "待核边")


def _find_files(data_dir: str, needles: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for root, _dirs, files in os.walk(data_dir):
        for name in files:
            low = name.casefold()
            if low.endswith((".json", ".jsonl", ".ndjson")) and any(n in low for n in needles):
                found.append(os.path.join(root, name))
    return sorted(found)


def load_bundle(data_dir: str) -> tuple[list[Ticket], list[Original], dict[str, Any]]:
    """从目录或单个 bundle JSON 装载。返回 (tickets, originals, extras)。"""
    if os.path.isfile(data_dir):
        bundle = json.load(open(data_dir, "r", encoding="utf-8"))
        return _load_bundle_dict(bundle)

    if not os.path.isdir(data_dir):
        raise FileNotFoundError(f"数据目录不存在或不可读: {data_dir}")

    extras: dict[str, Any] = {}
    tickets: list[Ticket] = []
    originals: list[Original] = []

    bundle_candidates = [
        os.path.join(data_dir, name)
        for name in os.listdir(data_dir)
        if name.casefold() in ("bundle.json", "case.json", "batch.json", "工单.json", "case_bundle.json")
    ]
    for path in bundle_candidates:
        if os.path.isfile(path):
            try:
                bundle = json.load(open(path, "r", encoding="utf-8"))
                t, o, e = _load_bundle_dict(bundle)
                return t, o, e
            except Exception:
                pass

    ticket_files = _find_files(data_dir, ("ticket", "paper", "纸票", "故障票", "票据"))
    original_files = _find_files(data_dir, ("original", "ledger", "traceback", "as_dict", "原件", "台账"))

    ticket_records: list[Any] = []
    for path in ticket_files:
        try:
            ticket_records.extend(_read_json_or_jsonl(path))
        except Exception:
            continue
    if ticket_records:
        tickets = load_tickets_from_records(ticket_records)

    original_records: list[Any] = []
    for path in original_files:
        try:
            original_records.extend(_read_json_or_jsonl(path))
        except Exception:
            continue
    if original_records:
        originals = load_originals_from_records(original_records)

    # 纯文本票目录：tickets/*.txt + 可选元数据
    txt_dir = os.path.join(data_dir, "tickets")
    if os.path.isdir(txt_dir):
        txt_tickets: list[Ticket] = []
        meta_by_id: dict[str, dict[str, Any]] = {}
        for meta_name in ("tickets.json", "meta.json", "metadata.json", "index.json"):
            meta_path = os.path.join(txt_dir, meta_name)
            if os.path.isfile(meta_path):
                for rec in _read_json_or_jsonl(meta_path):
                    if isinstance(rec, dict):
                        rid = _first_key(rec, TICKET_ID_KEYS)
                        if rid is not None:
                            meta_by_id[str(rid)] = rec
        for name in sorted(os.listdir(txt_dir)):
            if not name.endswith(".txt"):
                continue
            tid = os.path.splitext(name)[0]
            text = open(os.path.join(txt_dir, name), "r", encoding="utf-8").read()
            meta = meta_by_id.get(tid, {})
            ticket = Ticket(
                tid=tid,
                order=int(_first_key(meta, ORDER_KEYS) or len(txt_tickets)),
                text=text,
                strict=_as_bool(_first_key(meta, TICKET_STRICT_KEYS), True),
                machines=tuple(_as_list(_first_key(meta, TICKET_MACHINE_KEYS))),
                shift=(lambda v: None if v is None else str(v))(_first_key(meta, SHIFT_KEYS)),
                product=(lambda v: None if v is None else str(v))(_first_key(meta, TICKET_PRODUCT_KEYS)),
            )
            try:
                ticket.frames = frames_from_text(text, ticket.strict)
            except Exception as exc:
                ticket.parse_error = f"{type(exc).__name__}: {exc}"
            txt_tickets.append(ticket)
        if txt_tickets:
            tickets = txt_tickets if not tickets else tickets + txt_tickets

    order_hint = extras.get("order")
    if order_hint and tickets:
        position = {str(tid): i for i, tid in enumerate(order_hint)}
        for ticket in tickets:
            if ticket.tid in position:
                ticket.order = position[ticket.tid]
        tickets.sort(key=lambda t: (t.order, natural_key(t.tid)))

    check_edge = extras.get("check_edge")
    return tickets, originals, {"check_edge": check_edge, "order": order_hint}


def _load_bundle_dict(bundle: dict[str, Any]) -> tuple[list[Ticket], list[Original], dict[str, Any]]:
    ticket_records = None
    for key in _BUNDLE_TICKET_KEYS:
        if key in bundle and isinstance(bundle[key], list):
            ticket_records = bundle[key]
            break
    original_records = None
    for key in _BUNDLE_ORIG_KEYS:
        if key in bundle and isinstance(bundle[key], list):
            original_records = bundle[key]
            break
    order_hint = None
    for key in _BUNDLE_ORDER_KEYS:
        value = bundle.get(key)
        if isinstance(value, list):
            order_hint = [str(v) for v in value]
            break
        if isinstance(value, dict) and isinstance(value.get("tickets"), list):
            order_hint = [str(v) for v in value["tickets"]]
            break
    check_edge = None
    for key in _BUNDLE_CHECK_KEYS:
        if bundle.get(key):
            check_edge = bundle[key]
            break

    tickets = load_tickets_from_records(ticket_records or [], order_hint=order_hint)
    originals = load_originals_from_records(original_records or [])

    bundle_shift = None
    for key in SHIFT_KEYS:
        if bundle.get(key) is not None:
            bundle_shift = str(bundle[key])
            break
    if bundle_shift is not None:
        for ticket in tickets:
            if ticket.shift is None:
                ticket.shift = bundle_shift
        for original in originals:
            if original.shift is None:
                original.shift = bundle_shift

    return tickets, originals, {"check_edge": check_edge, "order": order_hint}


# ---------------------------------------------------------------------------
# 对账主流程
# ---------------------------------------------------------------------------

def reconcile(
    tickets: list[Ticket],
    originals: list[Original],
    check_edge: tuple[str, str] | None = None,
) -> dict[str, Any]:
    adj = build_edges(tickets, originals)
    engine = MatchingEngine(tickets, originals, adj)
    k = engine.global_max()
    base = engine.maximum_matching()
    fixed = engine.fixed_edges(base, k)
    fixed_set = set(fixed)

    canonical = engine.canonical_example(k)
    canonical_map = {item["ticket"]: item["original"] for item in canonical}

    ticket_reports = []
    for ticket in sorted(tickets, key=lambda t: (t.order, natural_key(t.tid))):
        candidates = adj.get(ticket.tid, []) if ticket.readable else []
        ticket_reports.append(
            {
                "ticket": ticket.tid,
                "order": ticket.order,
                "product": ticket.product,
                "strict": ticket.strict,
                "allowed_machines": list(ticket.machines),
                "shift": ticket.shift,
                "readable": ticket.readable,
                "parse_error": ticket.parse_error,
                "frame_projection": [f.as_list() for f in (ticket.frames or [])],
                "candidate_originals": candidates,
                "candidate_count": len(candidates),
                "canonical_original": canonical_map.get(ticket.tid),
                "matched_in_canonical": canonical_map.get(ticket.tid) is not None,
                "can_be_unmatched_in_same_size": (
                    engine.ticket_can_be_unmatched(ticket.tid, k) if ticket.readable else True
                ),
                "fixed_original": next((oid for (tid, oid) in fixed if tid == ticket.tid), None),
            }
        )

    unreadable = [
        {"ticket": t.tid, "order": t.order, "reason": t.parse_error or "未读出任何帧", "text_head": t.text[:200]}
        for t in sorted(tickets, key=lambda t: (t.order, natural_key(t.tid)))
        if not t.readable
    ]

    edges = [
        {"ticket": tid, "original": oid}
        for tid in engine.ticket_ids
        for oid in adj.get(tid, [])
    ]

    groups = build_groups(tickets, originals, adj)

    edge_checks: list[dict[str, Any]] = []
    if check_edge is not None:
        tid, oid = check_edge
        dual = engine.edge_dual_lists(tid, oid, k)
        edge_checks.append(
            {
                "edge": {"ticket": tid, "original": oid},
                "is_fixed": (tid, oid) in fixed_set,
                "in_candidate_graph": oid in adj.get(tid, []),
                "same_size_lists": dual,
            }
        )

    unmatched_in_canonical = [item["ticket"] for item in canonical if item["original"] is None]
    original_sequence = [
        item["original"] if item["original"] is not None else "未配" for item in canonical
    ]

    return {
        "meta": {
            "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "tblib_version": TBLIB_VERSION,
            "rules": {
                "text_parser": "tblib.Traceback.from_string(text, strict=<ticket.strict>)",
                "dict_reader": "tblib.Traceback.from_dict(as_dict)",
                "match_fields": ["co_filename", "co_name(仅纸面写出方法名时核)", "tb_lineno"],
                "ignored_evidence": ["tb_frame.f_lineno", "f_globals/__name__", "f_locals"],
                "constraints": ["帧序列等长且逐帧顺序一致", "原件机台 ∈ 票允许机台", "同一班 shift 相等", "每票/每原件至多一次"],
            },
        },
        "counts": {
            "tickets_total": len(tickets),
            "tickets_readable": sum(1 for t in tickets if t.readable),
            "tickets_unreadable": len(unreadable),
            "originals_total": len(originals),
            "edges_total": len(edges),
            "maximum_bindings": k,
            "fixed_edges_count": len(fixed),
            "canonical_matched_tickets": k,
            "canonical_unmatched_tickets": len(unmatched_in_canonical),
        },
        "maximum_example": {
            "order_basis": "工单给定纸票次序；原号按自然序；未配排在一切原号之后",
            "assignments": canonical,
            "original_sequence_in_ticket_order": original_sequence,
            "unmatched_tickets": unmatched_in_canonical,
        },
        "fixed_relations": [{"ticket": tid, "original": oid} for tid, oid in fixed],
        "tickets": ticket_reports,
        "unreadable_tickets": unreadable,
        "edges": edges,
        "groups": groups,
        "edge_checks": edge_checks,
    }


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------

def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def render_markdown(report: dict[str, Any], group_detail: bool = False) -> str:
    c = report["counts"]
    out: list[str] = []
    out.append("# 纸质故障票 × tblib 原件 最大装订对账报告")
    out.append("")
    out.append(f"- 生成时间：{report['meta']['generated_at']}")
    out.append(f"- 解析库：tblib {report['meta']['tblib_version']}（`Traceback.from_string` / `Traceback.from_dict` 真实规则）")
    out.append(f"- 纸票 {c['tickets_total']} 张（可读 {c['tickets_readable']}，不可读 {c['tickets_unreadable']}）；结构化原件 {c['originals_total']} 件；候选边 {c['edges_total']} 条")
    out.append(f"- **最多可装订 {c['maximum_bindings']} 张纸票**；所有同样大装订单都成立的固定关系 {c['fixed_edges_count']} 条")
    out.append("")

    out.append("## 一、可重查的最大装订示例（规范序）")
    me = report["maximum_example"]
    out.append(f"排序口径：{me['order_basis']}。")
    rows = []
    for item in me["assignments"]:
        rows.append([item["ticket"], item["original"] if item["original"] is not None else "未配"])
    out.append(_md_table(["工单次序纸票", "对应原号"], rows))
    out.append("")
    out.append("原号序列（按纸票次序，未配殿后）：`" + " → ".join(me["original_sequence_in_ticket_order"]) + "`")
    if me["unmatched_tickets"]:
        out.append(f"规范示例中未配纸票：{', '.join(me['unmatched_tickets'])}")
    out.append("")

    out.append("## 二、确实固定的关系（在所有同样大装订单中都成立）")
    if report["fixed_relations"]:
        out.append(_md_table(["纸票", "固定原号"], [[r["ticket"], r["original"]] for r in report["fixed_relations"]]))
    else:
        out.append("无固定边：最大装订存在多种同样大方案，没有任何一对在所有方案中都成立。")
    out.append("")

    out.append("## 三、每票可参与的原件与未配可能性")
    rows = []
    for t in report["tickets"]:
        if not t["readable"]:
            rows.append([t["ticket"], "不可读", "—", "—", "是（不参加配对）", t["parse_error"] or ""])
            continue
        rows.append(
            [
                t["ticket"],
                ", ".join(t["candidate_originals"]) if t["candidate_originals"] else "（无兼容原件）",
                t["candidate_count"],
                t["canonical_original"] or "未配",
                "可以" if t["can_be_unmatched_in_same_size"] else "不可以",
                t["fixed_original"] or "—",
            ]
        )
    out.append(_md_table(
        ["纸票", "可参与原号", "候选数", "规范示例原号", "另一份同大清单中可否未配", "固定原号"],
        rows,
    ))
    out.append("")

    out.append("## 四、不能读出帧、不参加配对的纸票")
    if report["unreadable_tickets"]:
        out.append(_md_table(
            ["纸票", "工单次序", "原因"],
            [[u["ticket"], u["order"], u["reason"]] for u in report["unreadable_tickets"]],
        ))
    else:
        out.append("无：所有纸票都用其记录的 strict 设置读出了至少一帧。")
    out.append("")

    out.append("## 五、按相同机台与投影归组的可能范围及计数")
    out.append("说明：同机台同栈的重复件只归组计数与给原号范围，不把每一对等同票/原件展开成边；完整成员见 JSON 的 `groups[*].original_members/ticket_members`（或加 `--group-detail`）。")
    rows = []
    for g in report["groups"]:
        or_ = g["original_range"]
        tr = g["ticket_range"]
        or_range = f"{or_['min']}~{or_['max']}（{or_['count']} 件）" if or_["count"] else "—"
        t_range = f"{tr['min']}~{tr['max']}（{tr['count']} 张）" if tr["count"] else "—"
        rows.append([g.get("shift") or "—", g["machine"], g["projection"], or_range, t_range])
    out.append(_md_table(["班", "机台", "帧投影（文件名#tb_lineno#方法）", "原件原号范围/计数", "可配纸票号范围/计数"], rows))
    if group_detail:
        out.append("")
        out.append("<details><summary>同组详情（原号/纸票号成员清单）</summary>")
        for g in report["groups"]:
            out.append("")
            out.append(
                f"- 班 `{g.get('shift') or '—'}` 机台 `{g['machine']}` 投影 `{g['projection']}`"
            )
            out.append(f"  - 原件原号（{g['original_count']}）：{', '.join(g['original_members']) or '—'}")
            out.append(f"  - 可配纸票（{g['ticket_count']}）：{', '.join(g['ticket_members']) or '—'}")
        out.append("")
        out.append("</details>")
    out.append("")

    if report["edge_checks"]:
        out.append("## 六、请核非固定边的两份同大清单")
        for check in report["edge_checks"]:
            e = check["edge"]
            dual = check["same_size_lists"]
            out.append(f"- 请核边：纸票 `{e['ticket']}` — 原号 `{e['original']}`；是否固定：{'是' if check['is_fixed'] else '否'}；在候选图中：{'是' if check['in_candidate_graph'] else '否'}")
            for kind, label in (("contains", "包含该边"), ("excludes", "不包含该边")):
                matching = dual[kind]
                size = dual.get(f"{kind}_size", len(matching))
                is_max = dual.get(f"{kind}_is_max", size == report["counts"]["maximum_bindings"])
                seq = ", ".join(f"{tid}→{oid}" for tid, oid in matching.items()) or "（空）"
                tag = "同大" if is_max else f"规模 {size}（小于最大 {report['counts']['maximum_bindings']}）"
                out.append(f"  - {label}（{tag}）：{seq}")
        out.append("")

    out.append("## 七、复跑方式")
    out.append("```bash")
    out.append("python case_reconcile/reconcile.py --data-dir <票与台账目录> --out-dir case_reconcile/out")
    out.append("# 对一条请核边给出双清单：")
    out.append("python case_reconcile/reconcile.py --data-dir <目录> --check-edge 7:A")
    out.append("```")
    out.append("输出 `binding_report.json`（全量可重查）与 `对账报告.md`（本报告）。")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="纸质故障票与 tblib 原件的最大装订对账")
    parser.add_argument("--data-dir", required=True, help="包含纸票与结构化原件的目录，或单个 bundle JSON 文件")
    parser.add_argument("--out-dir", default=os.path.join(_HERE, "out"), help="报告输出目录")
    parser.add_argument("--check-edge", default=None, help="请核非固定边，格式 纸票号:原号，如 7:A")
    parser.add_argument("--group-detail", action="store_true", help="Markdown 中也展开组成员（JSON 始终含成员）")
    args = parser.parse_args(argv)

    check_edge = None
    if args.check_edge:
        if ":" not in args.check_edge:
            parser.error("--check-edge 格式应为 纸票号:原号")
        tid, oid = args.check_edge.split(":", 1)
        check_edge = (tid.strip(), oid.strip())

    try:
        tickets, originals, extras = load_bundle(args.data_dir)
    except (FileNotFoundError, PermissionError, OSError) as exc:
        print(f"[错误] 无法读取数据目录 {args.data_dir}：{type(exc).__name__}: {exc}", file=sys.stderr)
        print("请在能访问票与台账文件的环境运行，或用 --data-dir 指定包含 "
              "tickets/*.json 与 originals/*.json（或单个 bundle JSON）的目录。", file=sys.stderr)
        return 2
    if check_edge is None and extras.get("check_edge"):
        raw_edge = extras["check_edge"]
        if isinstance(raw_edge, dict):
            et = raw_edge.get("ticket") or raw_edge.get("ticket_id") or raw_edge.get("纸票")
            eo = raw_edge.get("original") or raw_edge.get("original_id") or raw_edge.get("原号")
            if et is not None and eo is not None:
                check_edge = (str(et), str(eo))
        elif isinstance(raw_edge, str) and ":" in raw_edge:
            et, eo = raw_edge.split(":", 1)
            check_edge = (et.strip(), eo.strip())

    report = reconcile(tickets, originals, check_edge=check_edge)

    os.makedirs(args.out_dir, exist_ok=True)
    json_path = os.path.join(args.out_dir, "binding_report.json")
    md_path = os.path.join(args.out_dir, "对账报告.md")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(report, group_detail=args.group_detail))

    c = report["counts"]
    print(f"纸票 {c['tickets_total']}（可读 {c['tickets_readable']}，不可读 {c['tickets_unreadable']}），"
          f"原件 {c['originals_total']}，最大装订 {c['maximum_bindings']}，固定边 {c['fixed_edges_count']}")
    print("规范最大示例：" + " → ".join(report["maximum_example"]["original_sequence_in_ticket_order"]))
    print("固定关系：" + ", ".join(f"{r['ticket']}={r['original']}" for r in report["fixed_relations"]) or "无")
    print(f"报告已写出：{json_path}")
    print(f"报告已写出：{md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
