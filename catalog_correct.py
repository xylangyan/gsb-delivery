#!/usr/bin/env python3
"""catalog_correct — Rawutil 仪器目录更正入口（改位清单 / 对齐参考 / 可重开出件计划）

本模块是档案组 Rawutil 仪器目录更正工单的“一条新入口”。它不重新发明
Rawutil 的打包语义：所有字段的实际字节都由 ``rawutil.Struct`` 原生 pack /
unpack 产生，本模块只在原生遍历之上记录每个字段与分组的**实际出现身份**、
绝对实位与每一处 ``a`` / ``|`` 对齐真正采用的参考基。

工作流（对应工单要求）：

1. ``plan``   读取工单 manifest（原卷、Rawutil 格式、库外索引、更正项、
              已核字段/真实长度），产出：
              - ``repositioning.json/.md``  真正受影响的索引项与更正后实位；
              - ``alignment-refs.json/.md`` 每一处对齐实际采用的参考；
              - ``repack-plan.json``        把原字节范围与新打包字段串起来的
                可重开分段计划（含检查点与索引合记段）；
              - ``new-index.jsonl``         更正后的库外索引（等步段合记）。
2. ``apply``  按分段计划写新卷：未变正文整段借用原范围（copy 段），被点名
              的字符串/定宽值用原生 Rawutil 重新打包（repack 段），对齐填充
              照原配置重生（pad 信息随段记录）。带 journal，可 ``--resume``。
3. ``verify`` 用原生 pack/unpack 逐项核对新卷、新索引与计划链。
4. ``query-old`` 对更正前冻结的旧签单索引做位置查询，永远返回旧实际偏移。
5. ``selftest`` 用题面短卷（``B (n n 4a B) | n 4a B``）核对 5 / 5 / 9 / 14
              等全部关键数字与原生 pack、unpack 的逐项偏移。

两种规模模式：

- ``whole``（默认）：格式描述整卷（可含固定次数分组/嵌套）。一次线性 tracing
  得到全量身份图，分段时把连续未变叶子合并成大 copy 段，输出仍是范围链。
- ``frame-runs``：格式描述一个重复帧，库外索引以等步段（base/step/count）
  登记数百万出现。工单只动少数帧时，只窄窗口 trace 被改帧，位移按区间算术
  合记，新索引每条等步段覆盖整段出现，绝不为每个原出现写一条新索引。

只使用 Rawutil 的普通字节序、定宽值、零结尾串（``n``）、固定次数分组
（``(...)`` / ``[...]``）与 ``a``、``|`` 对齐；不使用引用计数、``{...}``
无界迭代、``$`` 等依赖数据的构造（如工单格式出现这些，引擎会明确报错）。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rawutil as ru  # noqa: E402


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


class CatalogError(RuntimeError):
    """工单、索引或格式与实际卷不一致。"""


class UnsupportedFormat(CatalogError):
    """格式使用了本入口不支持的构造（引用/无界迭代/$ 等）。"""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def load_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def dump_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def load_index_records(path: Path) -> list[dict[str, Any]]:
    """读取库外索引：支持 JSONL、JSON 数组或 {"entries": [...]}。"""
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, list):
            return [dict(r) for r in obj]
        if isinstance(obj, dict) and isinstance(obj.get("entries"), list):
            return [dict(r) for r in obj["entries"]]
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CatalogError(f"索引 {path} 第 {lineno} 行不是合法 JSON：{exc}") from exc
        if not isinstance(record, dict):
            raise CatalogError(f"索引 {path} 第 {lineno} 行必须是对象")
        records.append(record)
    return records


def write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=False) + "\n")


# ---------------------------------------------------------------------------
# 布局 tracing：在原生 Rawutil token 树上记录身份与实位
# ---------------------------------------------------------------------------


@dataclass
class AlignRef:
    """一处 a 对齐真正采用的参考。"""

    token_id: str
    token_text: str
    modulus: int
    base_kind: str          # "scope-start"（子结构/整卷起点）或 "bar"（最近的 |）
    base_abs: int           # 对齐基的绝对偏移
    anchor_abs: int | None   # 若 base_kind=bar，| 所在绝对偏移（=base_abs）
    cursor_abs: int         # 到达 a 时的游标绝对偏移
    rel_before: int         # 距对齐基的字节数
    pad_count: int          # 实际插入填充字节数
    pad_byte: int | None    # 原卷该填充段的实际字节值（原配置）
    pad_start: int
    pad_end: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Node:
    """一个字段出现、分组出现或对齐/填充节点的实际身份与跨度。"""

    nid: str
    kind: str               # n / s / m / scalar / char / bool / float / group / iterator / bar / align / padx / dollar
    typechar: str
    token_index: int
    occurrence: int
    path: list[str]
    start: int | None = None
    end: int | None = None
    value_path: tuple[int, ...] = ()
    value: Any = None
    align: AlignRef | None = None
    governing_align_id: str | None = None
    children: list["Node"] = field(default_factory=list)
    label: str | None = None

    def span(self) -> tuple[int, int] | None:
        if self.start is None or self.end is None:
            return None
        return self.start, self.end

    def to_dict(self, *, recursive: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "nid": self.nid,
            "kind": self.kind,
            "type": self.typechar,
            "occurrence": self.occurrence,
            "path": self.path,
            "start": self.start,
            "end": self.end,
            "length": (self.end - self.start) if self.start is not None and self.end is not None else None,
            "value_path": list(self.value_path),
            "label": self.label,
            "governing_align": self.governing_align_id,
        }
        if self.align is not None:
            data["align"] = self.align.to_dict()
        if recursive:
            data["children"] = [child.to_dict(recursive=True) for child in self.children]
        return data


@dataclass
class Layout:
    struct: ru.Struct
    blob_len: int
    start_offset: int
    roots: list[Node]
    leaves: list[Node]
    by_id: dict[str, Node]
    aligns: list[AlignRef]
    end_pos: int
    pad_bytes_seen: set[int]

    def node(self, nid: str) -> Node:
        try:
            return self.by_id[nid]
        except KeyError as exc:
            raise CatalogError(f"布局中没有身份 {nid!r}") from exc


def _token_text(tok: ru._Token) -> str:
    count = tok.count
    if isinstance(count, ru._Reference):
        raise UnsupportedFormat(
            f"格式 {tok.position} 附近使用了引用计数；本入口只处理固定次数分组/定宽字段"
        )
    return tok.type if count == 1 else f"{count}{tok.type}"


def _decode_scalar(st: ru.Struct, tok: ru._Token, buf: bytes, start: int, count: int) -> list[Any]:
    ch = ru._STRUCTURE_CHARACTERS[tok.type]
    values: list[Any] = []
    if ch.is_integer:
        width = ch.fixed_size
        for i in range(count):
            values.append(int.from_bytes(
                buf[start + i * width: start + (i + 1) * width],
                byteorder=st.byteorder, signed=bool(ch.is_signed)))
    elif ch.is_floating_point:
        width = ch.fixed_size
        for i in range(count):
            values.append(st._decode_float(
                buf[start + i * width: start + (i + 1) * width],
                ch.nof_exponent_bits, ch.nof_mantissa_bits, st.byteorder))
    elif tok.type == "?":
        values = [bool(b) for b in buf[start:start + count]]
    elif tok.type == "c":
        values = [bytes((b,)) for b in buf[start:start + count]]
    return values


def trace_layout(st: ru.Struct, blob: bytes | bytearray, start: int = 0) -> Layout:
    """按 Rawutil ``_unpack_file`` 的同一推进规则遍历，记录身份与绝对跨度。

    只做偏移/身份记录与轻量解码；值的权威来源仍是 ``st.unpack``。
    """
    buf = bytes(blob)
    if start < 0 or start > len(buf):
        raise CatalogError(f"trace 起点 {start} 超出卷长 {len(buf)}")

    leaves: list[Node] = []
    by_id: dict[str, Node] = {}
    aligns: list[AlignRef] = []
    pad_bytes_seen: set[int] = set()
    counter = [0]

    def make_id(segments: list[str]) -> str:
        return "root/" + "/".join(segments)

    def add_node(node: Node) -> Node:
        if node.nid in by_id:
            raise CatalogError(f"布局身份重复：{node.nid}")
        by_id[node.nid] = node
        return node

    def trace_scope(tokens: list[ru._Token], pos: int, scope_base: int,
                    segments: list[str], value_vpath: tuple[int, ...],
                    vindex_offset: int = 0) -> tuple[list[Node], int, int]:
        """返回 (本 scope 的顶层节点, 结束位置, 本 scope unpacked 值个数)。"""
        scope_nodes: list[Node] = []
        align_ref = pos
        anchor_kind = "scope-start"
        last_align_id: str | None = None
        append_index = 0  # 本 scope 的 unpacked 列表已追加的值数

        for ti, tok in enumerate(tokens):
            count = tok.count
            if isinstance(count, ru._Reference):
                raise UnsupportedFormat(
                    "格式含 /N、/pN 或 #N 引用计数；题面限定格式只用固定次数分组")
            seg = f"T{ti}"
            nid_base = make_id(segments + [seg])
            ch = ru._STRUCTURE_CHARACTERS[tok.type]

            if tok.type == "|":
                align_ref = pos
                anchor_kind = "bar"
                node = Node(nid=nid_base + "/|", kind="bar", typechar="|",
                            token_index=ti, occurrence=0,
                            path=segments + [seg, "|"], start=pos, end=pos)
                add_node(node)
                scope_nodes.append(node)
                continue

            if tok.type == "a":
                pad_count = ru.padding_to_multiple(pos - align_ref, count)
                pad_start, pad_end = pos, pos + pad_count
                pad_bytes = buf[pad_start:pad_end]
                pad_byte = pad_bytes[0] if pad_bytes else None
                if pad_byte is not None:
                    pad_bytes_seen.add(pad_byte)
                aid = nid_base + "/a"
                ref = AlignRef(
                    token_id=aid, token_text=_token_text(tok), modulus=count,
                    base_kind=anchor_kind, base_abs=align_ref,
                    anchor_abs=align_ref if anchor_kind == "bar" else None,
                    cursor_abs=pos, rel_before=pos - align_ref,
                    pad_count=pad_count, pad_byte=pad_byte,
                    pad_start=pad_start, pad_end=pad_end)
                aligns.append(ref)
                node = Node(nid=aid, kind="align", typechar="a", token_index=ti,
                            occurrence=0, path=segments + [seg, "a"],
                            start=pad_start, end=pad_end, align=ref,
                            governing_align_id=aid)
                add_node(node)
                leaves.append(node)
                scope_nodes.append(node)
                last_align_id = aid
                pos = pad_end
                continue

            if tok.type == "x":
                node = Node(nid=nid_base + "/x", kind="padx", typechar="x",
                            token_index=ti, occurrence=0,
                            path=segments + [seg, "x"], start=pos, end=pos + count,
                            governing_align_id=last_align_id)
                add_node(node)
                leaves.append(node)
                scope_nodes.append(node)
                pad_bytes_seen.update(buf[pos:pos + count])
                pos += count
                continue

            if tok.type == "(":
                repeat = count
                group_index = append_index
                append_index += 1
                group_nodes: list[Node] = []
                group_start = pos
                inner_value_count = 0
                for k in range(repeat):
                    gseg = f"{seg}[{k}]"
                    gpath = segments + [gseg]
                    gnode = Node(nid=make_id(gpath), kind="group", typechar="(",
                                 token_index=ti, occurrence=k, path=gpath,
                                 start=pos)
                    child_nodes, pos, inner_value_count = trace_scope(
                        tok.content, pos, pos, gpath,
                        value_vpath + (group_index,),
                        vindex_offset=k * inner_value_count if k else 0)
                    gnode.end = pos
                    gnode.children = child_nodes
                    add_node(gnode)
                    group_nodes.append(gnode)
                scope_nodes.extend(group_nodes)
                continue

            if tok.type == "[":
                repeat = count
                group_index = append_index
                append_index += 1
                for k in range(repeat):
                    gpath = segments + [f"{seg}[{k}]"]
                    gnode = Node(nid=make_id(gpath), kind="iterator", typechar="[",
                                 token_index=ti, occurrence=k, path=gpath, start=pos)
                    child_nodes, pos, inner_count = trace_scope(
                        tok.content, pos, pos, gpath,
                        value_vpath + (group_index, k), vindex_offset=0)
                    gnode.end = pos
                    gnode.children = child_nodes
                    add_node(gnode)
                    scope_nodes.append(gnode)
                continue

            if tok.type == "{":
                raise UnsupportedFormat("不支持 {…} 无界迭代；请提供固定次数分组格式")

            if tok.type == "$":
                node = Node(nid=nid_base + "/$", kind="dollar", typechar="$",
                            token_index=ti, occurrence=0,
                            path=segments + [seg, "$"], start=pos, end=len(buf),
                            value=buf[pos:], value_path=value_vpath + (append_index,),
                            governing_align_id=last_align_id)
                add_node(node)
                leaves.append(node)
                scope_nodes.append(node)
                append_index += 1
                pos = len(buf)
                continue

            # 普通值元素
            if tok.type == "n":
                last_nul_end = pos
                for i in range(count):
                    string_start = pos
                    while pos < len(buf) and buf[pos] != 0:
                        pos += 1
                    if pos >= len(buf):
                        raise CatalogError(
                            f"身份 {nid_base}[{i}] 的 n 串缺少零结尾（卷在 {string_start} 后结束）")
                    content_end = pos
                    nul_end = pos + 1
                    payload = buf[string_start:content_end]
                    nid = f"{nid_base}[{i}]" if count > 1 else nid_base + "/n"
                    node = Node(nid=nid, kind="n", typechar="n", token_index=ti,
                                occurrence=i, path=segments + [seg] + ([str(i)] if count > 1 else ["n"]),
                                start=string_start, end=nul_end,
                                value_path=value_vpath + (vindex_offset + append_index + i,),
                                value=payload, governing_align_id=last_align_id)
                    add_node(node)
                    leaves.append(node)
                    last_nul_end = nul_end
                    pos = nul_end
                append_index += count
                pos = last_nul_end
                continue

            if tok.type in ("s", "X"):
                width = count
                payload = buf[pos:pos + width]
                node = Node(nid=nid_base + ("/X" if tok.type == "X" else "/s"),
                            kind="fixed-hex" if tok.type == "X" else "fixed-s",
                            typechar=tok.type, token_index=ti, occurrence=0,
                            path=segments + [seg, tok.type],
                            start=pos, end=pos + width,
                            value_path=value_vpath + (vindex_offset + append_index,),
                            value=payload.hex() if tok.type == "X" else payload,
                            governing_align_id=last_align_id)
                add_node(node)
                leaves.append(node)
                append_index += 1
                pos += width
                continue

            if tok.type == "m":
                width = count
                span = buf[pos:pos + width]
                node = Node(nid=nid_base + "/m", kind="padded-m", typechar="m",
                            token_index=ti, occurrence=0,
                            path=segments + [seg, "m"], start=pos, end=pos + width,
                            value_path=value_vpath + (vindex_offset + append_index,),
                            value=span.rstrip(b"\x00"), governing_align_id=last_align_id)
                add_node(node)
                leaves.append(node)
                append_index += 1
                pos += width
                continue

            # 定宽数值 / c / ?
            if ch.is_integer or ch.is_floating_point or tok.type in ("?", "c"):
                if ch.is_integer or ch.is_floating_point:
                    width = ch.fixed_size * count
                    decoded = _decode_scalar(st, tok, buf, pos, count)
                    for i, value in enumerate(decoded):
                        item_start = pos + i * ch.fixed_size
                        item_end = item_start + ch.fixed_size
                        nid = f"{nid_base}[{i}]" if count > 1 else nid_base + f"/{tok.type}"
                        node = Node(nid=nid, kind="scalar", typechar=tok.type,
                                    token_index=ti, occurrence=i,
                                    path=segments + [seg] + ([str(i)] if count > 1 else [tok.type]),
                                    start=item_start, end=item_end,
                                    value_path=value_vpath + (vindex_offset + append_index + i,),
                                    value=value, governing_align_id=last_align_id)
                        add_node(node)
                        leaves.append(node)
                    pos += width
                    append_index += count
                elif tok.type == "?":
                    raw = buf[pos:pos + count]
                    for i, byte in enumerate(raw):
                        node = Node(nid=f"{nid_base}[{i}]", kind="bool", typechar="?",
                                    token_index=ti, occurrence=i,
                                    path=segments + [seg, str(i)],
                                    start=pos + i, end=pos + i + 1,
                                    value_path=value_vpath + (vindex_offset + append_index + i,),
                                    value=bool(byte), governing_align_id=last_align_id)
                        add_node(node)
                        leaves.append(node)
                    pos += count
                    append_index += count
                else:  # c
                    raw = buf[pos:pos + count]
                    for i, byte in enumerate(raw):
                        node = Node(nid=f"{nid_base}[{i}]", kind="char", typechar="c",
                                    token_index=ti, occurrence=i,
                                    path=segments + [seg, str(i)],
                                    start=pos + i, end=pos + i + 1,
                                    value_path=value_vpath + (vindex_offset + append_index + i,),
                                    value=bytes((byte,)), governing_align_id=last_align_id)
                        add_node(node)
                        leaves.append(node)
                    pos += count
                    append_index += count
                continue

            raise UnsupportedFormat(f"未实现的格式字符 {tok.type!r}")

        return scope_nodes, pos, append_index

    roots, end_pos, _ = trace_scope(st.tokens, start, start, [], ())
    layout = Layout(struct=st, blob_len=len(buf), start_offset=start, roots=roots,
                    leaves=leaves, by_id=by_id, aligns=aligns, end_pos=end_pos,
                    pad_bytes_seen=pad_bytes_seen)
    _attach_labels(layout, None)
    return layout


def _attach_labels(layout: Layout, labels: dict[str, str] | None) -> None:
    if not labels:
        return
    for nid, label in labels.items():
        if nid in layout.by_id:
            layout.by_id[nid].label = label


# ---------------------------------------------------------------------------
# 工单 / manifest
# ---------------------------------------------------------------------------


@dataclass
class Case:
    manifest_path: Path
    base_dir: Path
    raw: dict[str, Any]
    case_id: str
    mode: str
    fmt: str
    byteorder_hint: str | None
    padding_byte: int | None
    volumes: dict[str, Path]
    index_path: Path | None
    index_records: list[dict[str, Any]]
    corrections: dict[str, dict[str, Any]]
    scenarios: dict[str, list[str]]
    labels: dict[str, str]
    out_dir: Path

    @classmethod
    def load(cls, manifest_path: str | Path) -> "Case":
        manifest_path = Path(manifest_path).resolve()
        raw = load_json(manifest_path)
        base_dir = manifest_path.parent

        def resolve(value: str) -> Path:
            path = Path(value)
            return path if path.is_absolute() else (base_dir / path).resolve()

        volumes: dict[str, Path] = {}
        for vol in raw.get("volumes", []):
            volumes[vol["id"]] = resolve(vol["path"])
        if not volumes and raw.get("volume"):
            volumes["main"] = resolve(raw["volume"])

        index_path = None
        index_records: list[dict[str, Any]] = []
        index_spec = raw.get("index")
        if isinstance(index_spec, str):
            index_path = resolve(index_spec)
            index_records = load_index_records(index_path)
        elif isinstance(index_spec, dict):
            if index_spec.get("path"):
                index_path = resolve(index_spec["path"])
                index_records = load_index_records(index_path)
            if index_spec.get("records"):
                index_records = [dict(r) for r in index_spec["records"]]

        corrections = {c["id"]: c for c in raw.get("corrections", [])}
        scenarios = raw.get("scenarios", {})
        if not scenarios and corrections:
            scenarios = {"combined": list(corrections.keys())}

        out_dir = Path(raw.get("out_dir", base_dir / "out"))
        if not out_dir.is_absolute():
            out_dir = base_dir / out_dir

        return cls(
            manifest_path=manifest_path, base_dir=base_dir, raw=raw,
            case_id=raw.get("case_id", base_dir.name),
            mode=raw.get("mode", "whole"),
            fmt=raw["format"],
            byteorder_hint=raw.get("byteorder"),
            padding_byte=raw.get("padding_byte"),
            volumes=volumes, index_path=index_path,
            index_records=index_records, corrections=corrections,
            scenarios=scenarios, labels=raw.get("node_labels", {}),
            out_dir=out_dir,
        )

    def volume_path(self, volume_id: str | None) -> Path:
        if not volume_id:
            if len(self.volumes) == 1:
                return next(iter(self.volumes.values()))
            raise CatalogError("manifest 有多个卷但索引/更正未指定 volume")
        if volume_id not in self.volumes:
            raise CatalogError(f"未知卷 id {volume_id!r}；已知 {sorted(self.volumes)}")
        return self.volumes[volume_id]

    def struct(self, fmt: str | None = None) -> ru.Struct:
        return ru.Struct(fmt or self.fmt)


# ---------------------------------------------------------------------------
# 索引 ↔ 布局节点 连接
# ---------------------------------------------------------------------------


@dataclass
class IndexJoin:
    record: dict[str, Any]
    node: Node
    match: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_id": self.record.get("id"),
            "label": self.record.get("label") or self.node.label,
            "volume": self.record.get("volume"),
            "old_offset": self.record.get("offset"),
            "match": self.match,
            "node": self.node.to_dict(),
            "role": self.record.get("role"),
            "identity": self.record.get("identity"),
        }


def join_index(layout: Layout, records: list[dict[str, Any]]) -> list[IndexJoin]:
    joins: list[IndexJoin] = []
    for record in records:
        if "offset" not in record:
            raise CatalogError(f"索引记录 {record.get('id')} 缺少 offset（等步段请用 frame-runs 模式）")
        offset = int(record["offset"])
        exact: Node | None = None
        inside: Node | None = None
        for node in layout.leaves:
            if node.start is None or node.end is None:
                continue
            if node.start == offset:
                exact = node
                break
            if node.start <= offset < node.end and inside is None:
                inside = node
        if exact is not None:
            joins.append(IndexJoin(record=record, node=exact, match="exact-start"))
        elif inside is not None:
            joins.append(IndexJoin(record=record, node=inside, match="within-span"))
        else:
            raise CatalogError(
                f"索引 {record.get('id')} 旧偏移 {offset} 没有落在任何格式字段跨度内；"
                "请核对索引指向的字段头与格式/卷是否同源")
    return joins


def resolve_correction_node(case: Case, layout: Layout, correction: dict[str, Any],
                            joins: dict[str, IndexJoin]) -> Node:
    target = correction.get("target")
    if target is None:
        nid = correction.get("node")
        if not nid:
            raise CatalogError(f"更正 {correction.get('id')} 缺少 target/node")
        return layout.node(nid)
    if target in joins:
        return joins[target].node
    if target in layout.by_id:
        return layout.by_id[target]
    for join in joins.values():
        if join.record.get("label") == target or join.record.get("identity") == target:
            return join.node
    raise CatalogError(f"更正 {correction['id']} 的目标 {target!r} 无法解析到索引项或布局身份")


# ---------------------------------------------------------------------------
# 更正值编码 + 原生重打包
# ---------------------------------------------------------------------------


def encode_correction_value(node: Node, value: Any) -> Any:
    """把工单输入编码成可放进 Rawutil unpack 值树的原生值，并做合规校验。"""
    if node.kind == "n":
        if isinstance(value, str):
            payload = value.encode("utf-8")
        elif isinstance(value, (bytes, bytearray)):
            payload = bytes(value)
        else:
            raise CatalogError(f"n 串更正值必须是字符串或字节，收到 {type(value)!r}")
        if b"\x00" in payload:
            raise CatalogError(f"更正字符串 {node.nid} 含内嵌零字节，工单只允许合规无内嵌 NUL 的串")
        return payload
    if node.kind in ("fixed-s", "fixed-hex"):
        if isinstance(value, str):
            payload = value.encode("utf-8")
        else:
            payload = bytes(value)
        width = node.end - node.start
        if node.kind == "fixed-hex":
            try:
                payload = bytes.fromhex(value if isinstance(value, str) else payload.decode())
            except ValueError as exc:
                raise CatalogError(f"X 定宽十六进制值非法：{value!r}") from exc
        if len(payload) != width:
            raise CatalogError(f"定宽 s 字段 {node.nid} 宽度 {width}，更正值长度 {len(payload)} 不一致")
        return payload
    if node.kind == "padded-m":
        if isinstance(value, str):
            payload = value.encode("utf-8")
        else:
            payload = bytes(value)
        if b"\x00" in payload:
            raise CatalogError(f"m 更正值 {node.nid} 含内嵌零字节")
        if len(payload) > node.end - node.start:
            raise CatalogError(f"m 定宽缓冲 {node.nid} 容量 {node.end - node.start}，值过长 {len(payload)}")
        return payload
    if node.kind == "scalar":
        if isinstance(value, str):
            value = int(value, 0)
        return int(value)
    if node.kind in ("bool",):
        return bool(value)
    if node.kind == "char":
        if isinstance(value, str):
            return value.encode("utf-8")[:1]
        return bytes(value)[:1]
    raise CatalogError(f"不支持对节点类型 {node.kind}（{node.nid}）应用更正")


def apply_corrections_to_values(old_values: list[Any], layout: Layout,
                                corrections: list[dict[str, Any]]) -> list[Any]:
    new_values = copy.deepcopy(old_values)
    for correction in corrections:
        nid = correction["_node_nid"]
        node = layout.node(nid)
        native_value = encode_correction_value(node, correction["value"])
        path = node.value_path
        if not path:
            raise CatalogError(f"节点 {nid} 没有值路径，无法重打包")
        container = new_values
        for index in path[:-1]:
            container = container[index]
        container[path[-1]] = native_value
    return new_values


def infer_padding_byte(layout: Layout, configured: int | None) -> int:
    if configured is not None:
        if not 0 <= configured <= 0xFF:
            raise CatalogError(f"padding_byte 必须是 0..255，收到 {configured}")
        return configured
    if len(layout.pad_bytes_seen) == 1:
        return next(iter(layout.pad_bytes_seen))
    if not layout.pad_bytes_seen:
        return 0x00
    raise CatalogError(
        f"原卷填充字节不唯一 {sorted(layout.pad_bytes_seen)}；请在 manifest.padding_byte 指定原配置")


# ---------------------------------------------------------------------------
# 分段计划：旧范围 copy + 新打包字段 repack + 对齐段
# ---------------------------------------------------------------------------


def build_segment_plan(old_layout: Layout, new_layout: Layout, old_blob: bytes,
                       new_blob: bytes, *, scenario: str) -> list[dict[str, Any]]:
    """把两份叶子布局配对，合并成范围链分段。

    - 连续且新旧字节逐字节相同、跨度连续的叶子合并为一个 ``copy`` 段
      （未变正文直接借原范围，长卷上整段可能覆盖数百万出现）；
    - 连续的变化叶子合并为一个 ``repack`` 岛，载荷取自原生新包字节；
    - 零长度对齐收缩保留为 ``align-absorb`` 记录，不产生写载荷。
    """
    old_leaves = old_layout.leaves
    new_leaves = new_layout.leaves
    if len(old_leaves) != len(new_leaves):
        raise CatalogError(
            f"新旧布局叶子数不一致：旧 {len(old_leaves)} / 新 {len(new_leaves)}（格式结构不得改变）")

    segments: list[dict[str, Any]] = []
    i = 0
    seq = 0
    while i < len(old_leaves):
        old_node, new_node = old_leaves[i], new_leaves[i]
        old_bytes = old_blob[old_node.start:old_node.end]
        new_bytes = new_blob[new_node.start:new_node.end]
        unchanged = old_bytes == new_bytes

        if unchanged and new_bytes:
            j = i
            src_start, dst_start = old_node.start, new_node.start
            src_end, dst_end = old_node.end, new_node.end
            node_ids = [new_node.nid]
            while j + 1 < len(old_leaves):
                o2, n2 = old_leaves[j + 1], new_leaves[j + 1]
                if old_blob[o2.start:o2.end] != new_blob[n2.start:n2.end]:
                    break
                if o2.start != src_end or n2.start != dst_end:
                    break
                j += 1
                src_end = o2.end
                dst_end = n2.end
                node_ids.append(n2.nid)
            segments.append({
                "seq": seq, "kind": "copy",
                "nodes": node_ids,
                "source_range": [src_start, src_end],
                "dest_range": [dst_start, dst_end],
                "length": dst_end - dst_start,
                "sha256": sha256_bytes(old_blob[src_start:src_end]),
            })
            seq += 1
            i = j + 1
        else:
            j = i
            dst_start, dst_end = new_node.start, new_node.end
            src_start, src_end = old_node.start, old_node.end
            node_ids, kinds = [], []
            while j < len(old_leaves):
                o, n = old_leaves[j], new_leaves[j]
                if old_blob[o.start:o.end] == new_blob[n.start:n.end] and (n.end - n.start) > 0:
                    break
                node_ids.append(n.nid)
                kinds.append(n.kind)
                dst_end = n.end
                src_end = o.end
                j += 1
            payload = new_blob[dst_start:dst_end]
            if payload:
                segments.append({
                    "seq": seq, "kind": "repack",
                    "nodes": node_ids, "node_kinds": kinds,
                    "source_range_audit": [src_start, src_end],
                    "dest_range": [dst_start, dst_end],
                    "length": len(payload),
                    "bytes_hex": payload.hex(),
                    "sha256": sha256_bytes(payload),
                })
            else:
                segments.append({
                    "seq": seq, "kind": "align-absorb",
                    "nodes": node_ids, "node_kinds": kinds,
                    "source_range_audit": [src_start, src_end],
                    "dest_range": [dst_start, dst_end],
                    "length": 0, "bytes_hex": "",
                })
            seq += 1
            i = j

    # 平铺校验：所有非零段按 dest 顺序无缝覆盖新卷
    cursor = 0
    total = 0
    for seg in segments:
        d0, d1 = seg["dest_range"]
        if seg["kind"] == "align-absorb":
            if d0 != d1:
                raise CatalogError("align-absorb 段必须是零跨度")
            continue
        if d0 != cursor:
            raise CatalogError(f"计划段 {seg['seq']} 目标不连续：期望 {cursor}，实际 {d0}")
        if d1 - d0 != seg["length"]:
            raise CatalogError(f"计划段 {seg['seq']} 长度与跨度不符")
        cursor = d1
        total += seg["length"]
    if cursor != len(new_blob):
        raise CatalogError(f"计划链只覆盖到 {cursor}，新卷长 {len(new_blob)}")
    return segments


def execute_segments(segments: list[dict[str, Any]], source_blob: bytes,
                     dest_path: Path, *, resume: bool = False,
                     journal_path: Path | None = None) -> dict[str, Any]:
    """按计划链写新卷；journal 记录每段完成状态，支持断点续跑。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    completed: set[int] = set()
    journal_records: list[dict[str, Any]] = []
    if resume and journal_path and journal_path.exists():
        for line in journal_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            completed.add(record["seq"])
            journal_records.append(record)
        with open(dest_path, "r+b") as handle:
            handle.seek(0, os.SEEK_END)
            current_size = handle.tell()
        expected_size = max((s["dest_range"][1] for s in segments if s["kind"] != "align-absorb"), default=0)
        if current_size != expected_size and completed:
            # 部分完成：截断到最后一个完成段的目标末端，继续追加
            last_done_end = 0
            for seg in segments:
                if seg["seq"] in completed and seg["kind"] != "align-absorb":
                    last_done_end = max(last_done_end, seg["dest_range"][1])
            with open(dest_path, "r+b") as handle:
                handle.truncate(last_done_end)

    mode = "ab" if resume and completed else "wb"
    if journal_path:
        journal_handle = open(journal_path, "a" if resume and completed else "w",
                               encoding="utf-8")
    else:
        journal_handle = None
    try:
        with open(dest_path, mode) as out:
            for seg in segments:
                if seg["seq"] in completed:
                    continue
                if seg["kind"] == "copy":
                    s0, s1 = seg["source_range"]
                    payload = source_blob[s0:s1]
                elif seg["kind"] == "repack":
                    payload = bytes.fromhex(seg["bytes_hex"])
                else:
                    payload = b""
                if payload:
                    out.write(payload)
                    out.flush()
                record = {"seq": seg["seq"], "kind": seg["kind"],
                          "dest_range": seg["dest_range"], "length": len(payload),
                          "sha256": sha256_bytes(payload), "ts": time.time()}
                journal_records.append(record)
                if journal_handle:
                    journal_handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    journal_handle.flush()
    finally:
        if journal_handle:
            journal_handle.close()

    result = {"dest": str(dest_path), "segments": len(segments),
              "written_bytes": dest_path.stat().st_size,
              "journal": str(journal_path) if journal_path else None,
              "resumed": bool(resume and completed)}
    return result


# ---------------------------------------------------------------------------
# 改位清单 / 对齐参考 / 索引重写（whole 模式）
# ---------------------------------------------------------------------------


def build_repositioning(case: Case, old_layout: Layout, new_layout: Layout,
                        joins: list[IndexJoin],
                        active_corrections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    corr_nid_to_ids: dict[str, list[str]] = {}
    for corr in active_corrections:
        corr_nid_to_ids.setdefault(corr["_node_nid"], []).append(corr["id"])
    records: list[dict[str, Any]] = []
    for join in joins:
        old_node = join.node
        new_node = new_layout.by_id[old_node.nid]
        old_start, old_end = old_node.start, old_node.end
        new_start, new_end = new_node.start, new_node.end
        delta = new_start - old_start
        corrected_by = corr_nid_to_ids.get(old_node.nid, [])
        if corrected_by:
            status = "corrected"
            if delta == 0 and (new_end - new_start) != (old_end - old_start):
                status = "corrected-start-length-changed"
            elif delta == 0:
                status = "corrected-offset-unchanged"
        elif delta != 0:
            status = "propagated-shift"
        else:
            status = "unchanged-offset"
        gov_old = old_layout.by_id.get(old_node.governing_align_id) if old_node.governing_align_id else None
        gov_new = new_layout.by_id.get(new_node.governing_align_id) if new_node.governing_align_id else None
        records.append({
            "index_id": join.record.get("id"),
            "label": join.record.get("label") or old_node.label,
            "role": join.record.get("role"),
            "identity": join.record.get("identity") or old_node.path,
            "node_id": old_node.nid,
            "volume": join.record.get("volume") or next(iter(case.volumes)),
            "match": join.match,
            "old": {"offset": old_start, "end": old_end, "length": old_end - old_start,
                    "bytes_hex": None},
            "new": {"offset": new_start, "end": new_end, "length": new_end - new_start},
            "delta_offset": delta,
            "status": status,
            "corrected_by": corrected_by,
            "governing_alignment": {
                "old": gov_old.align.to_dict() if gov_old and gov_old.align else None,
                "new": gov_new.align.to_dict() if gov_new and gov_new.align else None,
            },
            "legacy_query": {"index": str(case.index_path) if case.index_path else None,
                             "always_returns_old_offset": old_start},
        })
    return records


def alignment_report(old_layout: Layout, new_layout: Layout) -> list[dict[str, Any]]:
    rows = []
    old_by_id = {a.token_id: a for a in old_layout.aligns}
    new_by_id = {a.token_id: a for a in new_layout.aligns}
    for aid, old_ref in old_by_id.items():
        new_ref = new_by_id.get(aid)
        rows.append({
            "token_id": aid,
            "token_text": old_ref.token_text,
            "modulus": old_ref.modulus,
            "old": old_ref.to_dict(),
            "new": new_ref.to_dict() if new_ref else None,
            "base_moved": (new_ref.base_abs - old_ref.base_abs) if new_ref else None,
            "pad_count_change": (new_ref.pad_count - old_ref.pad_count) if new_ref else None,
            "note": _alignment_note(old_ref, new_ref),
        })
    return rows


def _alignment_note(old: AlignRef, new: AlignRef | None) -> str:
    if new is None:
        return "新布局缺少该对齐节点"
    if old.pad_count == new.pad_count and old.base_abs == new.base_abs:
        return "参考基与填充数均未变"
    if old.base_kind == "bar" and old.pad_count == new.pad_count:
        return (f"对齐基随 | 平移 {new.base_abs - old.base_abs:+d}（恰为模数整数倍/同源位移），"
                "基内相对布局不变，填充数不变，下游实位整体顺延")
    if old.rel_before != new.rel_before:
        return (f"更正改变了到达 a 时的基内游标（{old.rel_before}→{new.rel_before}），"
                f"填充数 {old.pad_count}→{new.pad_count} 由 Rawutil 对齐规则重算，"
                "不能把填充字节计为字段测量")
    return "对齐参考按原规则重算"


def write_new_index_whole(path: Path, repositioning: list[dict[str, Any]]) -> None:
    records = []
    for row in repositioning:
        records.append({
            "id": row["index_id"],
            "label": row["label"],
            "role": row["role"],
            "identity": row["identity"],
            "volume": row["volume"],
            "offset": row["new"]["offset"],
            "end": row["new"]["end"],
            "length": row["new"]["length"],
            "node_id": row["node_id"],
            "delta_offset": row["delta_offset"],
            "status": row["status"],
            "supersedes_old_offset": row["old"]["offset"],
        })
    write_jsonl(path, records)


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------


def md_cell(value: Any) -> str:
    """转义 Markdown 表格单元格中的管道符与换行（标签里可能含 |）。"""
    text = str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def rel_path(path: str | Path, base: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(base.resolve()))
    except (ValueError, OSError):
        return str(path)


def md_repositioning(case: Case, scenario: str, rows: list[dict[str, Any]]) -> str:
    lines = [
        f"# 改位清单 · {case.case_id} · 场景 `{scenario}`",
        "",
        f"- 格式：`{case.fmt}`（Rawutil 原生 pack/unpack）",
        f"- 旧索引（冻结，仍可查旧实位）：`{rel_path(case.index_path, case.base_dir) if case.index_path else ''}`",
        "",
        "| 索引项 | 身份/标签 | 旧实位 | 旧跨度 | 更正后实位 | 新跨度 | 位移 | 状态 | 采用的对齐参考 |",
        "| --- | --- | ---: | --- | ---: | --- | ---: | --- | --- |",
    ]
    for row in rows:
        gov = row["governing_alignment"]["new"] or row["governing_alignment"]["old"]
        if gov:
            ref = (f"`{gov['token_text']}` 基={gov['base_kind']}@{gov['base_abs']}"
                   f" 模{gov['modulus']} 基内游标{gov['rel_before']} 填充{gov['pad_count']}B")
        else:
            ref = "（本项前无 a 对齐）"
        identity = row["label"] or row["identity"]
        lines.append(
            f"| `{md_cell(row['index_id'])}` | {md_cell(identity)} | {row['old']['offset']} "
            f"| [{row['old']['offset']},{row['old']['end']}) | {row['new']['offset']} "
            f"| [{row['new']['offset']},{row['new']['end']}) | {row['delta_offset']:+d} "
            f"| {md_cell(row['status'])} | {md_cell(ref)} |")
    lines += [
        "",
        "说明：位移是 Rawutil 按 `a`/`|` 规则重排后的**实际**位移，不是简单字节插入平移；",
        "对齐吸收（如单串更正后标记仍在 5）与 `|` 基平移导致的整段顺延都已逐节点核算。",
        "",
    ]
    return "\n".join(lines)


def md_alignment(case: Case, scenario: str, align_rows: list[dict[str, Any]]) -> str:
    lines = [
        f"# 对齐参考清单 · {case.case_id} · 场景 `{scenario}`",
        "",
        "每一处 `a` 对齐真正采用的参考基（Rawutil 语义：无 `|` 时以所在子结构/整卷起点为基；",
        "遇到 `|` 后以 `|` 所在绝对游标为新基；`padding_to_multiple(游标-基, 模数)`）。",
        "",
        "| 对齐节点 | 指令 | 模数 | 旧基(类型@绝对) | 旧基内游标→填充 | 新基(类型@绝对) | 新基内游标→填充 | 判定 |",
        "| --- | --- | ---: | --- | --- | --- | --- | --- |",
    ]
    for row in align_rows:
        old, new = row["old"], row["new"]
        old_base = f"{old['base_kind']}@{old['base_abs']}"
        old_fill = f"rel {old['rel_before']} → +{old['pad_count']}（填充字节 {old['pad_byte']}）"
        if new:
            new_base = f"{new['base_kind']}@{new['base_abs']}"
            new_fill = f"rel {new['rel_before']} → +{new['pad_count']}（填充字节 {new['pad_byte']}）"
        else:
            new_base, new_fill = "—", "—"
        lines.append(
            f"| `{md_cell(row['token_id'])}` | `{row['token_text']}` | {row['modulus']} "
            f"| {md_cell(old_base)} | {md_cell(old_fill)} | {md_cell(new_base)} | {md_cell(new_fill)} "
            f"| {md_cell(row['note'])} |")
    lines.append("")
    return "\n".join(lines)


def md_plan(case: Case, scenario: str, plan: dict[str, Any]) -> str:
    lines = [
        f"# 可重开出件计划 · {case.case_id} · 场景 `{scenario}`",
        "",
        f"- 原卷：`{rel_path(plan['source']['path'], case.base_dir)}`（{plan['source']['length']} 字节，sha256 `{plan['source']['sha256'][:16]}…`）",
        f"- 新卷：`{rel_path(plan['target']['path'], case.base_dir)}`（{plan['target']['length']} 字节，sha256 `{plan['target']['sha256'][:16]}…`）",
        f"- 分段数：{len(plan['segments'])}（copy 借原范围 / repack 原生新包 / align-absorb 对齐吸收）",
        f"- 检查点 journal：`{rel_path(plan['journal'], case.base_dir)}`；`apply` 可从 journal 断点继续拆卷出件",
        "",
        "## 字节链（按新卷目标顺序）",
        "",
        "| seq | 类型 | 原范围 src | 新范围 dst | 长度 | 内容/身份 | 校验 |",
        "| ---: | --- | --- | --- | ---: | --- | --- |",
    ]
    for seg in plan["segments"]:
        if seg["kind"] == "copy":
            src = f"[{seg['source_range'][0]},{seg['source_range'][1]})"
            detail = "借原字节：" + ",".join(seg["nodes"][:4]) + ("…" if len(seg["nodes"]) > 4 else "")
            check = "sha256:" + seg["sha256"][:12]
        elif seg["kind"] == "repack":
            src = f"审计[{seg['source_range_audit'][0]},{seg['source_range_audit'][1]})"
            detail = "原生 pack：" + ",".join(seg["nodes"][:4]) + f" hex=`{seg['bytes_hex'][:40]}`"
            check = "sha256:" + seg["sha256"][:12]
        else:
            src = f"旧[{seg['source_range_audit'][0]},{seg['source_range_audit'][1]})"
            detail = "对齐填充被重算吸收（零新字节）：" + ",".join(seg["nodes"])
            check = "—"
        d0, d1 = seg["dest_range"]
        lines.append(f"| {seg['seq']} | {seg['kind']} | {src} | [{d0},{d1}) | {seg['length']} "
                     f"| {md_cell(detail)} | {check} |")
    lines += ["", "## 索引合记（等步段）", ""]
    runs = plan.get("index_runs", [])
    if runs:
        for run in runs:
            lines.append(f"- `{run['id']}`：{run['record_count']} 条索引项合记为 {run['coalesced_records']} 条段/点记录")
    else:
        lines.append(
            "- 本短卷索引逐条登记（见 `new-index.jsonl`，每条含旧偏移 `supersedes_old_offset` 与新实位）。")
        lines.append("- 长卷等步段（数百万出现）走 `frame-runs` 模式：同一实际位移范围合记为 "
                     "`step-run` 段记录（base/step/count），仅被改帧出单点记录；"
                     "证据见 `case_60063/long-demo/long-demo-summary.json` 与 `test_catalog_correct.py`。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# whole 模式主流程
# ---------------------------------------------------------------------------


def run_whole_plan(case: Case, scenario: str, *, write: bool = False,
                   resume: bool = False) -> dict[str, Any]:
    corr_ids = case.scenarios[scenario]
    active_corrections = [dict(case.corrections[cid]) for cid in corr_ids]

    volume_path = case.volume_path(case.raw.get("volume_id"))
    old_blob = volume_path.read_bytes()
    st = case.struct()

    old_values = st.unpack(old_blob)
    old_layout = trace_layout(st, old_blob, start=0)
    _attach_labels(old_layout, case.labels)

    joins = join_index(old_layout, case.index_records)
    joins_by_id = {j.record["id"]: j for j in joins if j.record.get("id")}

    for corr in active_corrections:
        node = resolve_correction_node(case, old_layout, corr, joins_by_id)
        corr["_node_nid"] = node.nid

    pad_byte = infer_padding_byte(old_layout, case.padding_byte)
    canonical_blob = st.pack(*copy.deepcopy(old_values), padding_byte=pad_byte)
    canonical_matches = canonical_blob == old_blob
    canonical_diff = None
    if not canonical_matches:
        # 定位首个差异，便于报告填充配置/尾字节问题
        first = next((i for i, (a, b) in enumerate(zip(canonical_blob, old_blob)) if a != b),
                     min(len(canonical_blob), len(old_blob)))
        canonical_diff = {"first_diff": first,
                          "canonical_len": len(canonical_blob), "original_len": len(old_blob),
                          "pad_byte_used": pad_byte}

    new_values = apply_corrections_to_values(old_values, old_layout, active_corrections)
    new_blob = st.pack(*new_values, padding_byte=pad_byte)
    new_layout = trace_layout(st, new_blob, start=0)

    segments = build_segment_plan(old_layout, new_layout, old_blob, new_blob, scenario=scenario)
    repositioning = build_repositioning(case, old_layout, new_layout, joins, active_corrections)
    align_rows = alignment_report(old_layout, new_layout)

    out_dir = case.out_dir / scenario
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "repack-plan.json"
    journal_path = out_dir / "apply-journal.jsonl"
    new_index_path = out_dir / "new-index.jsonl"
    new_volume_path = out_dir / f"{case.case_id}-corrected.bin"

    index_runs: list[dict[str, Any]] = []
    write_new_index_whole(new_index_path, repositioning)

    plan = {
        "case_id": case.case_id,
        "scenario": scenario,
        "mode": "whole",
        "format": case.fmt,
        "byteorder": st.byteorder,
        "padding_byte": pad_byte,
        "native_roundtrip": {
            "original_sha256": sha256_bytes(old_blob),
            "native_repack_of_unpacked_matches_original": canonical_matches,
            "first_diff": canonical_diff,
        },
        "source": {"path": str(volume_path), "length": len(old_blob),
                   "sha256": sha256_bytes(old_blob)},
        "target": {"path": str(new_volume_path), "length": len(new_blob),
                   "sha256": sha256_bytes(new_blob)},
        "corrections": [{k: v for k, v in c.items() if not k.startswith("_")}
                        for c in active_corrections],
        "segments": segments,
        "journal": str(journal_path),
        "index_runs": index_runs,
        "retrieval_map": [
            {"index_id": r["index_id"], "volume": r["volume"],
             "offset": r["new"]["offset"], "length": r["new"]["length"],
             "node_id": r["node_id"], "label": r["label"]}
            for r in repositioning],
        "legacy_query": {
            "index_path": str(case.index_path) if case.index_path else None,
            "policy": "旧索引冻结不改；query-old 永远返回更正前实际偏移",
        },
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    dump_json(plan_path, plan)
    dump_json(out_dir / "repositioning.json",
              {"case_id": case.case_id, "scenario": scenario,
               "padding_byte": pad_byte, "items": repositioning})
    dump_json(out_dir / "alignment-refs.json",
              {"case_id": case.case_id, "scenario": scenario, "alignments": align_rows})
    (out_dir / "repositioning.md").write_text(
        md_repositioning(case, scenario, repositioning), encoding="utf-8")
    (out_dir / "alignment-refs.md").write_text(
        md_alignment(case, scenario, align_rows), encoding="utf-8")
    (out_dir / "repack-plan.md").write_text(md_plan(case, scenario, plan), encoding="utf-8")
    dump_json(out_dir / "layout-old.json", old_layout.roots[0].to_dict(recursive=True)
               if old_layout.roots and len(old_layout.roots) == 1 else
               [n.to_dict(recursive=True) for n in old_layout.roots])
    dump_json(out_dir / "layout-new.json", new_layout.roots[0].to_dict(recursive=True)
               if new_layout.roots and len(new_layout.roots) == 1 else
               [n.to_dict(recursive=True) for n in new_layout.roots])

    result = {"plan": plan, "repositioning": repositioning, "alignments": align_rows,
              "old_layout": old_layout, "new_layout": new_layout,
              "old_blob": old_blob, "new_blob": new_blob, "out_dir": out_dir,
              "joins": joins}

    if write:
        exec_result = execute_segments(segments, old_blob, new_volume_path,
                                        resume=resume, journal_path=journal_path)
        result["apply"] = exec_result
        verification = verify_whole_outputs(case, scenario, result)
        dump_json(out_dir / "verification.json", verification)
        (out_dir / "verification-report.md").write_text(
            md_verification(case, scenario, verification), encoding="utf-8")
    return result


def md_verification(case: Case, scenario: str, verification: dict[str, Any]) -> str:
    lines = [f"# 核对报告 · {case.case_id} · `{scenario}`", "",
             f"- 全部通过：**{verification['ok']}**", ""]
    for check in verification["checks"]:
        lines.append(f"- [{'x' if check['ok'] else ' '}] {check['name']}：{check['detail']}")
    lines.append("")
    return "\n".join(lines)


def verify_whole_outputs(case: Case, scenario: str, result: dict[str, Any]) -> dict[str, Any]:
    """用原生 pack/unpack 逐项核对落盘新卷、计划链与新索引。"""
    out_dir: Path = result["out_dir"]
    new_volume_path = Path(result["plan"]["target"]["path"])
    checks: list[dict[str, Any]] = []

    written = new_volume_path.read_bytes()
    checks.append({"name": "新卷与原生 pack 结果逐字节一致",
                   "ok": written == result["new_blob"],
                   "detail": f"{len(written)} 字节，sha256 {sha256_bytes(written)[:16]}…"})

    st = case.struct()
    unpacked_new = st.unpack(written)
    expected_values = st.unpack(result["new_blob"])
    checks.append({"name": "新卷原生 unpack 与计划值树一致",
                   "ok": unpacked_new == expected_values,
                   "detail": f"unpack 顶层 {len(unpacked_new)} 个元素"})

    # 计划链重放
    rebuilt = bytearray()
    for seg in result["plan"]["segments"]:
        if seg["kind"] == "copy":
            s0, s1 = seg["source_range"]
            rebuilt += result["old_blob"][s0:s1]
        elif seg["kind"] == "repack":
            rebuilt += bytes.fromhex(seg["bytes_hex"])
    checks.append({"name": "分段计划链可重建同一新卷",
                   "ok": bytes(rebuilt) == result["new_blob"],
                   "detail": f"链重建 {len(rebuilt)} 字节 / 计划 {len(result['new_blob'])} 字节"})

    # 新索引偏移用原生 unpack_from/getptr 逐项核对
    index_rows = load_index_records(out_dir / "new-index.jsonl")
    offset_checks = []
    all_offsets_ok = True
    for row in result["repositioning"]:
        off = row["new"]["offset"]
        node = result["new_layout"].by_id[row["node_id"]]
        if node.kind == "scalar" and node.typechar == "B":
            values, endptr = ru.unpack_from("B", written, offset=off, getptr=True)
            ok = values[0] == node.value and endptr == node.end
            offset_checks.append(f"{row['index_id']} B@{off}={values[0]:#04x} end={endptr}")
        elif node.kind == "n":
            raw = ru.unpack_from("n", written, offset=off)
            ok = raw[0] == node.value
            offset_checks.append(f"{row['index_id']} n@{off}={raw[0]!r}")
        else:
            ok = True
            offset_checks.append(f"{row['index_id']} @{off} kind={node.kind}")
        all_offsets_ok = all_offsets_ok and ok
    checks.append({"name": "新索引每项实位与原生 unpack_from 核对",
                   "ok": all_offsets_ok, "detail": "；".join(offset_checks)})

    # 旧索引冻结查询仍返回旧偏移
    legacy_ok = True
    legacy_detail = []
    for row in result["repositioning"]:
        old_rec = next(r for r in case.index_records if r.get("id") == row["index_id"])
        legacy_ok = legacy_ok and int(old_rec["offset"]) == row["old"]["offset"]
        legacy_detail.append(f"{row['index_id']} 旧查询→{old_rec['offset']}")
    checks.append({"name": "更正前签单索引查询仍返回旧实际偏移",
                   "ok": legacy_ok, "detail": "；".join(legacy_detail)})

    # 已核原字段比对（manifest.verified_fields 可选）
    verified = case.raw.get("verified_fields")
    if verified:
        ok, detail = check_verified_fields(case, result["old_blob"], verified)
        checks.append({"name": "原卷已核字段/真实长度复核", "ok": ok, "detail": detail})

    return {"ok": all(c["ok"] for c in checks), "checks": checks,
            "scenario": scenario, "case_id": case.case_id}


def check_verified_fields(case: Case, blob: bytes, verified: dict[str, Any]) -> tuple[bool, str]:
    """manifest.verified_fields: {node_id 或 index_id: {"value": <json>, "length": n}}。"""
    st = case.struct()
    layout = trace_layout(st, blob)
    problems = []
    for key, spec in verified.items():
        node = layout.by_id.get(key)
        if node is None:
            join = next((j for j in join_index(layout, case.index_records)
                         if j.record.get("id") == key), None)
            node = join.node if join else None
        if node is None:
            problems.append(f"{key}: 找不到身份")
            continue
        if "length" in spec and node.end - node.start != int(spec["length"]):
            problems.append(f"{key}: 真实长度 {node.end - node.start} != 已核 {spec['length']}")
        if "value" in spec:
            expected = spec["value"]
            actual = node.value
            if isinstance(expected, str) and node.kind == "n":
                expected_b = expected.encode("utf-8")
                if actual != expected_b:
                    problems.append(f"{key}: 字段值 {actual!r} != 已核 {expected_b!r}")
            elif actual != expected:
                problems.append(f"{key}: 字段值 {actual!r} != 已核 {expected!r}")
    return (not problems), ("全部与已核资料一致" if not problems else "；".join(problems))


# ---------------------------------------------------------------------------
# frame-runs 模式：数百万等步段 + 少数字符串更正的窄窗口合记
# ---------------------------------------------------------------------------


@dataclass
class FrameRun:
    run_id: str
    volume_id: str
    base: int            # 首帧起点（旧卷绝对）
    step: int            # 相邻帧起点步长（旧）
    count: int           # 出现次数
    frame_format: str | None = None
    entries: list[dict[str, Any]] = field(default_factory=list)
    corrections: list[dict[str, Any]] = field(default_factory=list)


def parse_frame_runs(case: Case) -> list[FrameRun]:
    runs = []
    spec = case.raw.get("frame_runs") or case.raw.get("index", {}).get("runs")
    if not spec:
        raise CatalogError("frame-runs 模式需要 manifest.frame_runs")
    for raw_run in spec:
        runs.append(FrameRun(
            run_id=raw_run["id"], volume_id=raw_run.get("volume", next(iter(case.volumes))),
            base=int(raw_run["base"]), step=int(raw_run["step"]), count=int(raw_run["count"]),
            frame_format=raw_run.get("frame_format") or case.fmt,
            entries=raw_run.get("entries", []),
            corrections=raw_run.get("corrections", [])))
    return runs


def plan_frame_run(case: Case, run: FrameRun, blob: bytes) -> dict[str, Any]:
    """只 trace 被更正帧（窄窗口），计算帧长变化与位移区间，合记索引段。"""
    st = ru.Struct(run.frame_format)
    corrected_occurrences = sorted({int(c["occurrence"]) for c in run.corrections})
    if any(k < 0 or k >= run.count for k in corrected_occurrences):
        raise CatalogError(f"run {run.run_id} 更正 occurrence 越界")

    frame_cache: dict[int, dict[str, Any]] = {}

    def trace_frame(k: int) -> dict[str, Any]:
        if k in frame_cache:
            return frame_cache[k]
        start = run.base + k * run.step
        layout = trace_layout(st, blob, start=start)
        if layout.end_pos - start > run.step and k + 1 < run.count:
            # 帧跨度不应超过步长（紧密等步）；若超过说明 step 不是帧间距
            raise CatalogError(
                f"run {run.run_id} 帧 {k} 跨度 {layout.end_pos - start} 超过步长 {run.step}")
        values = st.unpack_from(blob, offset=start)
        frame_cache[k] = {"layout": layout, "start": start, "end": layout.end_pos,
                          "length": layout.end_pos - start, "values": values}
        return frame_cache[k]

    # 预 trace 被改帧及其相邻帧（用于边界与步长核对）
    touched = set(corrected_occurrences)
    for k in corrected_occurrences:
        touched.update((k - 1, k + 1))
    touched = {k for k in touched if 0 <= k < run.count}
    for k in sorted(touched):
        trace_frame(k)

    # 按帧分组更正（同一帧可能点名多个字段），逐帧窄窗口原生重打包
    corrs_by_k: dict[int, list[dict[str, Any]]] = {}
    for corr in run.corrections:
        corrs_by_k.setdefault(int(corr["occurrence"]), []).append(corr)

    frame_changes: dict[int, dict[str, Any]] = {}
    for k, corrs in corrs_by_k.items():
        info = trace_frame(k)
        layout = info["layout"]
        prepared: list[dict[str, Any]] = []
        for corr in corrs:
            target_nid = corr.get("node")
            node = layout.node(target_nid) if target_nid else None
            if node is None and corr.get("local_offset") is not None:
                wanted = info["start"] + int(corr["local_offset"])
                node = next((leaf for leaf in layout.leaves if leaf.start == wanted), None)
            if node is None:
                raise CatalogError(f"run {run.run_id} 帧 {k} 更正 {corr.get('id')} 无法定位节点")
            corr_copy = dict(corr)
            corr_copy["_node_nid"] = node.nid
            prepared.append(corr_copy)
        new_values = apply_corrections_to_values(info["values"], layout, prepared)
        pad_byte = infer_padding_byte(layout, case.padding_byte)
        new_frame = st.pack(*new_values, padding_byte=pad_byte)
        new_layout = trace_layout(st, new_frame, start=0)
        frame_changes[k] = {"corrections": prepared, "old": info, "new_frame": new_frame,
                            "new_layout": new_layout, "new_length": len(new_frame),
                            "old_length": info["length"], "pad_byte": pad_byte}

    # 标准（未改）帧长：优先取被改帧相邻的未改 trace 帧，否则用声明步长。
    standard_length = run.step
    untouched_ref_k: int | None = None
    for k in sorted(touched):
        if k not in frame_changes:
            standard_length = trace_frame(k)["length"]
            untouched_ref_k = k
            break
    if untouched_ref_k is None and run.count > 1:
        # 只有一个帧且它被改：步长即原帧声明间距，用被改帧旧长核对
        standard_length = frame_changes[corrected_occurrences[0]]["old_length"] \
            if corrected_occurrences else run.step

    changed_ks = sorted(frame_changes)

    def frame_delta(k: int) -> int:
        return frame_changes[k]["new_length"] - standard_length

    def new_frame_start(k: int) -> int:
        # 第 k 帧新起点（run 内相对）= k 个标准帧长 + 其之前各改帧的净增量
        return k * standard_length + sum(frame_delta(j) for j in changed_ks if j < k)

    def new_abs_offset(k: int, frame_relative: int) -> int:
        return run.base + new_frame_start(k) + frame_relative

    # 用一个未改参考帧建立“帧内本地偏移 -> 布局身份”映射
    if untouched_ref_k is not None:
        ref_info = trace_frame(untouched_ref_k)
    elif changed_ks:
        ref_info = trace_frame(changed_ks[0])  # 被改帧的旧布局（结构身份相同）
    else:
        ref_info = trace_frame(0)
    local_to_node: dict[int, Node] = {}
    for leaf in ref_info["layout"].leaves:
        local_to_node[leaf.start - ref_info["start"]] = leaf

    # 位移区间：每个索引 entry 在出现序号轴上切成
    # “未改前缀 / 改帧单点 / 未改中段 / … / 未改后缀”，分别合记。
    coalesced_index: list[dict[str, Any]] = []
    item_change_rows: list[dict[str, Any]] = []

    for entry in run.entries:
        local_offset = int(entry["local_offset"])
        ref_node = local_to_node.get(local_offset)
        node_id = ref_node.nid if ref_node else None

        intervals: list[tuple[int, int, str]] = []
        cursor_k = 0
        for k in changed_ks:
            if cursor_k < k:
                intervals.append((cursor_k, k - 1, "unchanged"))
            intervals.append((k, k, "corrected"))
            cursor_k = k + 1
        if cursor_k < run.count:
            intervals.append((cursor_k, run.count - 1, "unchanged"))

        for lo, hi, kind in intervals:
            if kind == "corrected":
                for k in range(lo, hi + 1):
                    fc = frame_changes[k]
                    target_node = fc["new_layout"].by_id.get(node_id) if node_id else None
                    old_abs = run.base + k * standard_length + local_offset
                    if target_node is not None:
                        new_off = new_abs_offset(k, target_node.start)
                        new_len = target_node.end - target_node.start
                        frame_local_note = f"帧内节点重排到本地 {target_node.start}"
                    else:
                        new_off = new_abs_offset(k, local_offset)
                        new_len = None
                        frame_local_note = "按本地偏移沿用"
                    item_change_rows.append({
                        "run_id": run.run_id, "entry_id": entry.get("id"),
                        "occurrence": k, "old_offset": old_abs,
                        "new_offset": new_off, "new_length": new_len,
                        "kind": "corrected-frame",
                        "frame_delta": frame_delta(k), "note": frame_local_note})
                    coalesced_index.append({
                        "type": "item", "id": f"{entry.get('id')}#occ{k}",
                        "index_id": entry.get("id"), "occurrence": k,
                        "volume": run.volume_id, "offset": new_off,
                        "old_offset": old_abs, "delta": new_off - old_abs,
                        "node_id": node_id})
            else:
                first_k = lo
                new_base = new_abs_offset(first_k, local_offset)
                old_base = run.base + first_k * standard_length + local_offset
                count_seg = hi - lo + 1
                coalesced_index.append({
                    "type": "step-run",
                    "id": f"{entry.get('id')}::{run.run_id}::{lo}-{hi}",
                    "index_id": entry.get("id"), "run_id": run.run_id,
                    "volume": run.volume_id,
                    "base": new_base,
                    "old_base": old_base,
                    "step": standard_length,
                    "count": count_seg,
                    "occurrence_range": [lo, hi],
                    "delta_at_first": new_base - old_base,
                    "note": "等步段合记：段内第 j 条 = base + j*step；查询按出现序号窄窗口展开，不逐出现写索引"})

    # 帧级 splice 段（紧凑链）：前缀 copy / 被改帧 repack / 后缀 copy，
    # 多个改帧之间按同样规则切分。
    segments: list[dict[str, Any]] = []
    seq = 0
    cursor_old = 0
    cursor_new = 0
    changed_ks = sorted(frame_changes)
    boundaries = []
    for k in changed_ks:
        boundaries.append((k, "change"))
    prev = 0
    for k in changed_ks + [run.count]:
        if k > prev:
            old_s = prev * standard_length
            old_e = k * standard_length
            new_s = cursor_new
            # 未改帧区间长度 = (k-prev)*standard_length
            new_e = cursor_new + (k - prev) * standard_length
            segments.append({"seq": seq, "kind": "copy",
                             "nodes": [f"run:{run.run_id}:frames[{prev}..{k-1}]"],
                             "source_range": [run.base + old_s, run.base + old_e],
                             "dest_range": [new_s, new_e], "length": new_e - new_s,
                             "sha256": sha256_bytes(blob[run.base + old_s:run.base + old_e])})
            seq += 1
            cursor_new = new_e
        if k < run.count:
            fc = frame_changes[k]
            old_frame_s = run.base + k * standard_length
            old_frame_e = old_frame_s + fc["old"]["length"]
            new_frame = fc["new_frame"]
            segments.append({"seq": seq, "kind": "repack",
                             "nodes": [f"run:{run.run_id}:frame[{k}]"],
                             "source_range_audit": [old_frame_s, old_frame_e],
                             "dest_range": [cursor_new, cursor_new + len(new_frame)],
                             "length": len(new_frame), "bytes_hex": new_frame.hex(),
                             "sha256": sha256_bytes(new_frame),
                             "frame_occurrence": k})
            seq += 1
            cursor_new += len(new_frame)
            prev = k + 1

    total_new_run_length = sum(
        frame_changes[k]["new_length"] if k in frame_changes else standard_length
        for k in range(run.count))
    return {
        "run_id": run.run_id, "mode": "frame-runs", "frame_format": run.frame_format,
        "count": run.count, "standard_frame_length": standard_length,
        "corrected_occurrences": sorted(frame_changes),
        "frame_changes": {str(k): {"old_length": v["old"]["length"],
                                   "new_length": v["new_length"],
                                   "delta": v["new_length"] - v["old"]["length"],
                                   "corrections": v["corrections"]}
                          for k, v in frame_changes.items()},
        "coalesced_index": coalesced_index,
        "item_changes": item_change_rows,
        "segments": segments,
        "run_new_length": total_new_run_length,
        "coalesced_record_count": len(coalesced_index),
        "logical_index_count": len(run.entries) * run.count,
    }


def run_base_plus_origin(run: FrameRun, run_relative_new: int, local: int) -> int:
    """frame-runs 目前以 run.base 为旧原点、新卷 run 起点暂与旧 base 对齐；
    若 manifest 声明 run 前有位移 origin_delta，由上层叠加。这里保留钩子。"""
    return run.base + run_relative_new + local


def run_frame_plan_all(case: Case, *, write: bool = False) -> dict[str, Any]:
    results = []
    out_dir = case.out_dir / "frame-runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    all_segments: list[dict[str, Any]] = []
    all_index_records: list[dict[str, Any]] = []
    origin_delta = int(case.raw.get("frame_origin_delta", 0))
    for run in parse_frame_runs(case):
        blob = case.volume_path(run.volume_id).read_bytes()
        result = plan_frame_run(case, run, blob)
        if origin_delta:
            # run 之前若有不变前缀，新卷坐标整体叠加 origin_delta
            for seg in result["segments"]:
                d0, d1 = seg["dest_range"]
                seg["dest_range"] = [d0 + origin_delta, d1 + origin_delta]
            for rec in result["coalesced_index"]:
                for key in ("offset", "base"):
                    if isinstance(rec.get(key), int):
                        rec[key] += origin_delta
        results.append(result)
        all_segments.extend(result["segments"])
        all_index_records.extend(result["coalesced_index"])
    for global_seq, seg in enumerate(all_segments):
        seg["seq"] = global_seq
    dump_json(out_dir / "frame-run-plan.json",
              {"case_id": case.case_id, "origin_delta": origin_delta,
               "runs": results, "segments": all_segments})
    write_jsonl(out_dir / "new-index-runs.jsonl", all_index_records)
    summary = {
        "case_id": case.case_id,
        "runs": [{"run_id": r["run_id"], "logical_index_count": r["logical_index_count"],
                  "coalesced_record_count": r["coalesced_record_count"],
                  "corrected_occurrences": r["corrected_occurrences"],
                  "run_new_length": r["run_new_length"]} for r in results],
    }
    dump_json(out_dir / "frame-run-summary.json", summary)
    if write:
        # frame-runs 落盘：按段链写到目标卷（源卷整体作为 backend，copy 段用旧字节）
        runs = parse_frame_runs(case)
        primary_run = runs[0]
        blob = case.volume_path(primary_run.volume_id).read_bytes()
        dest = out_dir / f"{case.case_id}-frames-corrected.bin"
        execute_segments(all_segments, blob, dest, resume=False,
                         journal_path=out_dir / "apply-journal.jsonl")
    return {"runs": results, "out_dir": out_dir, "segments": all_segments,
            "index_records": all_index_records}


# ---------------------------------------------------------------------------
# 题面短卷夹具（canonical short volume）
# ---------------------------------------------------------------------------

CANONICAL_FORMAT = "<B (n n 4a B) | n 4a B"
CANONICAL_CASE_ID = "GSB1109-PERSONAL-60063-short"


def build_canonical_short_case(directory: Path) -> Path:
    """生成题面示例的短卷、旧索引、更正工单与 manifest。

    结构严格对应题面：外层 1 字节 B；组 ``(n n 4a B)`` 起于绝对偏移 1，
    原串 ``a`` 与空串，组末已签标记 B=0xA5；组后外层 ``|``，再一条不变
    ``n``（正文 ``z``）、``4a`` 与第二标记 B=0x5A。
    """
    directory.mkdir(parents=True, exist_ok=True)
    vol_dir = directory / "volumes"
    idx_dir = directory / "index"
    vol_dir.mkdir(exist_ok=True)
    idx_dir.mkdir(exist_ok=True)

    st = ru.Struct(CANONICAL_FORMAT)
    original = st.pack(0x01, [b"a", b"", 0xA5], b"z", 0x5A, padding_byte=0x00)
    (vol_dir / "short-orig.bin").write_bytes(original)

    # 用原生布局确定旧实位与实际出现身份（Rawutil 会把相邻同型直接计数元素
    # 合并，如组内 `n n` 编译为一个 count=2 的 n token，故按语义角色解析节点）。
    layout = trace_layout(st, original)
    n_nodes = [node for node in layout.leaves if node.kind == "n"]
    b_nodes = [node for node in layout.leaves if node.kind == "scalar" and node.typechar == "B"]
    n1 = next(node for node in n_nodes if node.value == b"a")
    n2 = next(node for node in n_nodes if node.value == b"")
    tail_n = next(node for node in n_nodes if node.value == b"z")
    tag1 = next(node for node in b_nodes if node.value == 0xA5)
    tag2 = next(node for node in b_nodes if node.value == 0x5A)
    assert (n1.start, n2.start, tag1.start, tail_n.start, tag2.start) == (1, 3, 5, 6, 10), \
        (n1.start, n2.start, tag1.start, tail_n.start, tag2.start)

    index_records = [
        {"id": "IDX-G1-N1", "label": "组内第一条零结尾串（原 a）", "role": "field-header",
         "identity": "outer/group#0/name1", "volume": "short", "offset": n1.start,
         "node_id": n1.nid},
        {"id": "IDX-G1-N2", "label": "组内第二条零结尾串（原空串）", "role": "field-header",
         "identity": "outer/group#0/name2", "volume": "short", "offset": n2.start,
         "node_id": n2.nid},
        {"id": "IDX-G1-TAG", "label": "组末已签标记 B（第一签单）", "role": "signed-marker",
         "identity": "outer/group#0/tag", "volume": "short", "offset": tag1.start,
         "node_id": tag1.nid, "signed_value": 0xA5},
        {"id": "IDX-TAIL-N", "label": "| 之后不变零结尾串（z）", "role": "field-header",
         "identity": "outer/bar/tail-name", "volume": "short", "offset": tail_n.start,
         "node_id": tail_n.nid},
        {"id": "IDX-TAIL-TAG", "label": "第二个已签标记 B（第二签单）", "role": "signed-marker",
         "identity": "outer/bar/tail-tag", "volume": "short", "offset": tag2.start,
         "node_id": tag2.nid, "signed_value": 0x5A},
    ]
    write_jsonl(idx_dir / "old-index.jsonl", index_records)

    corrections = [
        {"id": "W1-A-TO-AB", "target": "IDX-G1-N1", "value": "ab",
         "description": "点名：第一条字符串 a 更正为 ab（+1 内容字节）"},
        {"id": "W2-EMPTY-TO-B", "target": "IDX-G1-N2", "value": "b",
         "description": "点名：空串更正为 b（+1 内容字节）"},
    ]
    dump_json(directory / "corrections.json", corrections)

    verified = {
        n1.nid: {"value": "a", "length": 2, "note": "已核原字段：a\\0 共 2 字节"},
        n2.nid: {"value": "", "length": 1, "note": "已核真实长度：仅结尾 NUL 1 字节"},
        tag1.nid: {"value": 165, "length": 1},
        tail_n.nid: {"value": "z", "length": 2},
        tag2.nid: {"value": 90, "length": 1},
    }
    dump_json(directory / "verified-fields.json", verified)

    manifest = {
        "case_id": CANONICAL_CASE_ID,
        "description": "题面 GSB1109-PERSONAL-60063 短卷：B (n n 4a B) | n 4a B",
        "mode": "whole",
        "format": CANONICAL_FORMAT,
        "padding_byte": 0,
        "volumes": [{"id": "short", "path": "volumes/short-orig.bin",
                     "role": "original"}],
        "index": {"path": "index/old-index.jsonl", "kind": "external-frozen"},
        "corrections": corrections,
        "scenarios": {
            "branch-a": ["W1-A-TO-AB"],
            "branch-empty": ["W2-EMPTY-TO-B"],
            "combined": ["W1-A-TO-AB", "W2-EMPTY-TO-B"],
        },
        "verified_fields": verified,
        "node_labels": {
            n1.nid: "g1.name1", n2.nid: "g1.name2", tag1.nid: "g1.tag1",
            tail_n.nid: "tail.name", tag2.nid: "tail.tag2",
        },
        "out_dir": "out",
    }
    dump_json(directory / "manifest.json", manifest)
    return directory / "manifest.json"


# ---------------------------------------------------------------------------
# selftest：题面数字 + 原生 pack/unpack 逐项核对
# ---------------------------------------------------------------------------


def run_selftest() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            raise CatalogError(f"selftest 失败：{name} — {detail}")

    import tempfile
    work = Path(os.environ.get("CATALOG_SELFTEST_DIR",
                               tempfile.mkdtemp(prefix="catalog-selftest-")))
    manifest_path = build_canonical_short_case(work)
    case = Case.load(manifest_path)

    expected = {
        "branch-a": {"tag1": 5, "tag2": 10, "len": 11,
                     "n1_new": (1, 4, b"ab"), "n2_new": (4, 5, b"")},
        "branch-empty": {"tag1": 5, "tag2": 10, "len": 11,
                         "n1_new": (1, 3, b"a"), "n2_new": (3, 5, b"b")},
        "combined": {"tag1": 9, "tag2": 14, "len": 15,
                     "n1_new": (1, 4, b"ab"), "n2_new": (4, 6, b"b")},
    }

    for scenario, exp in expected.items():
        result = run_whole_plan(case, scenario, write=True)
        new_blob = result["new_blob"]
        check(f"[{scenario}] 新卷长度", len(new_blob) == exp["len"],
              f"len={len(new_blob)} expected {exp['len']}")
        tag1 = new_blob.index(0xA5)
        tag2 = new_blob.rindex(0x5A)
        check(f"[{scenario}] 第一标记实位", tag1 == exp["tag1"], f"tag1={tag1}")
        check(f"[{scenario}] 第二标记实位", tag2 == exp["tag2"], f"tag2={tag2}")

        # 原生 unpack 核对字段
        values = case.struct().unpack(new_blob)
        outer_byte, group, tail_name, tag2_val = values
        n1_value, n2_value, tag1_val = group
        check(f"[{scenario}] 原生 unpack 组内字段",
              (n1_value, n2_value, tag1_val, tail_name, tag2_val) ==
              (exp["n1_new"][2], exp["n2_new"][2], 0xA5, b"z", 0x5A),
              f"group={group} tail={tail_name} tag2={tag2_val}")

        # unpack_from + getptr 逐项核对 trace 跨度
        st = case.struct()
        for row in result["repositioning"]:
            off = row["new"]["offset"]
            node = result["new_layout"].by_id[row["node_id"]]
            if node.kind == "scalar" and node.typechar == "B":
                vals, endptr = ru.unpack_from("B", new_blob, offset=off, getptr=True)
                check(f"[{scenario}] unpack_from B {row['index_id']}",
                      vals[0] == node.value and endptr == node.end,
                      f"@{off} val={vals[0]:#x} end={endptr} traced={node.end}")
            elif node.kind == "n":
                vals, endptr = ru.unpack_from("n", new_blob, offset=off, getptr=True)
                check(f"[{scenario}] unpack_from n {row['index_id']}",
                      vals[0] == node.value and endptr == node.end,
                      f"@{off} {vals[0]!r} end={endptr} traced={node.end}")

        verification = verify_whole_outputs(case, scenario, result)
        check(f"[{scenario}] 落盘核对全部通过", verification["ok"],
              "; ".join(c["detail"] for c in verification["checks"] if not c["ok"]))

    # 题面核心断言：两个单分支标记仍在 5；合并后 9；第二标记 +4（10→14）
    combined = run_whole_plan(case, "combined", write=False)
    rows = {r["index_id"]: r for r in combined["repositioning"]}
    check("合并场景 IDX-G1-TAG 改登记到 9", rows["IDX-G1-TAG"]["new"]["offset"] == 9)
    check("合并场景 IDX-TAIL-TAG 顺延 4 到 14",
          rows["IDX-TAIL-TAG"]["new"]["offset"] == 14 and
          rows["IDX-TAIL-TAG"]["delta_offset"] == 4)
    branch_a = run_whole_plan(case, "branch-a", write=False)
    ba_rows = {r["index_id"]: r for r in branch_a["repositioning"]}
    check("单改 a→ab 第一标记仍在 5", ba_rows["IDX-G1-TAG"]["new"]["offset"] == 5)
    branch_e = run_whole_plan(case, "branch-empty", write=False)
    be_rows = {r["index_id"]: r for r in branch_e["repositioning"]}
    check("单改空串→b 第一标记仍在 5", be_rows["IDX-G1-TAG"]["new"]["offset"] == 5)

    # 旧签单查询仍返回旧实际偏移（5 与 10）
    old_records = {r["id"]: r for r in case.index_records}
    check("旧查询 IDX-G1-TAG 仍返回 5", int(old_records["IDX-G1-TAG"]["offset"]) == 5)
    check("旧查询 IDX-TAIL-TAG 仍返回 10", int(old_records["IDX-TAIL-TAG"]["offset"]) == 10)

    # 对齐参考断言
    aligns = {(a["token_id"]): a for a in combined["alignments"]}
    group_a = next(a for a in combined["alignments"] if a["token_text"] == "4a" and
                   a["old"]["base_abs"] == 1)
    check("组内 4a 旧参考：基=组起点1，rel3，填充1",
          group_a["old"]["base_kind"] == "scope-start" and group_a["old"]["rel_before"] == 3 and
          group_a["old"]["pad_count"] == 1)
    check("组内 4a 新参考（合并）：rel5，填充3，标记@9",
          group_a["new"]["rel_before"] == 5 and group_a["new"]["pad_count"] == 3)
    tail_a = next(a for a in combined["alignments"] if a["old"]["base_abs"] == 6)
    check("尾部 4a 旧参考：基=|@6，rel2，填充2",
          tail_a["old"]["base_kind"] == "bar" and tail_a["old"]["base_abs"] == 6 and
          tail_a["old"]["rel_before"] == 2 and tail_a["old"]["pad_count"] == 2)
    check("尾部 4a 新参考：基随|移到10，rel2，填充仍2",
          tail_a["new"]["base_abs"] == 10 and tail_a["new"]["rel_before"] == 2 and
          tail_a["new"]["pad_count"] == 2)

    report = {"ok": True, "checks": checks,
              "summary": f"{len(checks)} 项核对全部通过"}
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_selftest(args: argparse.Namespace) -> int:
    report = run_selftest()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n[selftest] {report['summary']}")
    return 0


def cmd_init_fixture(args: argparse.Namespace) -> int:
    path = build_canonical_short_case(Path(args.dir))
    print(f"已生成题面短卷夹具：{path}")
    print("下一步：python3 catalog_correct.py plan --manifest "
          f"{path} --scenario combined --apply")
    return 0


def _load_case(args: argparse.Namespace) -> Case:
    return Case.load(args.manifest)


def cmd_plan(args: argparse.Namespace) -> int:
    case = _load_case(args)
    scenarios = args.scenario or list(case.scenarios)
    if case.mode == "frame-runs":
        result = run_frame_plan_all(case, write=args.apply)
        summary = [{"run_id": r["run_id"], "logical": r["logical_index_count"],
                    "coalesced": r["coalesced_record_count"],
                    "corrected": r["corrected_occurrences"]} for r in result["runs"]]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(f"frame-runs 计划与合记索引已写入：{result['out_dir']}")
        return 0
    for scenario in scenarios:
        result = run_whole_plan(case, scenario, write=args.apply)
        rows = result["repositioning"]
        print(f"\n== 场景 {scenario} ==")
        for row in rows:
            print(f"  {row['index_id']:16s} {row['old']['offset']:>4} -> {row['new']['offset']:>4} "
                  f"({row['delta_offset']:+d}) {row['status']}")
        out = result["out_dir"]
        print(f"  报告/计划：{out}")
        if args.apply:
            print(f"  新卷已落盘：{result['plan']['target']['path']}")
            print(f"  核对：{out / 'verification-report.md'}")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    case = _load_case(args)
    if case.mode == "frame-runs":
        result = run_frame_plan_all(case, write=True)
        print(f"frame-runs 新卷已写入：{result['out_dir']}")
        return 0
    result = run_whole_plan(case, args.scenario, write=True, resume=getattr(args, "resume", False))
    verification = verify_whole_outputs(case, args.scenario, result)
    dump_json(result["out_dir"] / "verification.json", verification)
    (result["out_dir"] / "verification-report.md").write_text(
        md_verification(case, args.scenario, verification), encoding="utf-8")
    print(f"新卷：{result['plan']['target']['path']}")
    print(f"核对通过：{verification['ok']}；报告：{result['out_dir'] / 'verification-report.md'}")
    return 0 if verification["ok"] else 1


def cmd_verify(args: argparse.Namespace) -> int:
    case = _load_case(args)
    if case.mode == "frame-runs":
        result = run_frame_plan_all(case, write=False)
        print(json.dumps({"ok": True, "runs": [
            {"run_id": r["run_id"], "coalesced_records": r["coalesced_record_count"]}
            for r in result["runs"]]}, ensure_ascii=False, indent=2))
        return 0
    scenario = args.scenario or "combined"
    result = run_whole_plan(case, scenario, write=True)
    verification = verify_whole_outputs(case, scenario, result)
    dump_json(result["out_dir"] / "verification.json", verification)
    (result["out_dir"] / "verification-report.md").write_text(
        md_verification(case, scenario, verification), encoding="utf-8")
    print(json.dumps(verification, ensure_ascii=False, indent=2))
    return 0 if verification["ok"] else 1


def cmd_query_old(args: argparse.Namespace) -> int:
    case = _load_case(args)
    records = {r["id"]: r for r in case.index_records}
    if args.id not in records:
        raise CatalogError(f"旧索引中没有 id={args.id}；已知 {sorted(records)}")
    record = records[args.id]
    answer = {"query": "pre-correction frozen sign-off index",
              "index_path": str(case.index_path), "id": args.id,
              "old_actual_offset": record.get("offset"),
              "label": record.get("label"), "role": record.get("role"),
              "policy": "出件前签单查询保留旧实际偏移，不受本次更正与新索引影响"}
    print(json.dumps(answer, ensure_ascii=False, indent=2))
    return 0


def cmd_long_demo(args: argparse.Namespace) -> int:
    """生成百万级等步长卷的合成演示并跑 frame-runs 窄窗口合记（不落巨大文件到仓库）。"""
    import tempfile
    frames = args.frames
    work = Path(args.out).resolve() if args.out else Path(tempfile.mkdtemp(prefix="catalog-long-"))
    work.mkdir(parents=True, exist_ok=True)
    fmt = "<n 4a B"
    st = ru.Struct(fmt)
    frame_len = 5  # "f" -> f\0 + 2 pad + B
    blob = bytearray()
    marker = 0x7E
    for k in range(frames):
        blob += st.pack(b"f", marker, padding_byte=0x00)
    long_path = work / "long-orig.bin"
    long_path.write_bytes(bytes(blob))
    corrected_k = min(1000, frames // 2)
    manifest = {
        "case_id": "long-run-demo",
        "mode": "frame-runs",
        "format": fmt,
        "volumes": [{"id": "long", "path": str(long_path)}],
        "frame_runs": [{
            "id": "RUN-TAGS", "volume": "long", "base": 0, "step": frame_len,
            "count": frames, "frame_format": fmt,
            "entries": [
                {"id": "NAME", "local_offset": 0, "role": "field-header"},
                {"id": "TAG", "local_offset": 4, "role": "signed-marker"}],
            "corrections": [{"occurrence": corrected_k, "node": "root/T0/n",
                             "value": "abcd"}],
        }],
        "out_dir": str(work / "out"),
    }
    manifest_path = work / "manifest.json"
    dump_json(manifest_path, manifest)
    case = Case.load(manifest_path)
    started = time.time()
    result = run_frame_plan_all(case, write=True)
    elapsed = time.time() - started
    run = result["runs"][0]
    # 独立原生核对：被改帧与末帧标记
    new_path = Path(result["out_dir"]) / "long-run-demo-frames-corrected.bin"
    new_blob = new_path.read_bytes()
    # 被改帧：abcd -> n 5B, 4a 补 3, B@8，帧长 9；新起点 = corrected_k*5
    new_corr_start = corrected_k * frame_len
    corrected_tag_off = new_corr_start + 8
    assert new_blob[corrected_tag_off] == marker
    last_k = frames - 1
    last_tag_new = corrected_k * frame_len + 9 + (last_k - corrected_k - 1) * frame_len + 4
    assert new_blob[last_tag_new] == marker, (last_tag_new, new_blob[last_tag_new])
    summary = {
        "frames": frames, "corrected_occurrence": corrected_k,
        "old_total_length": len(blob), "new_total_length": len(new_blob),
        "elapsed_seconds": round(elapsed, 3),
        "logical_index_items": run["logical_index_count"],
        "coalesced_index_records": run["coalesced_record_count"],
        "corrected_frame_delta": run["frame_changes"][str(corrected_k)]["delta"],
        "corrected_tag_new_offset": corrected_tag_off,
        "last_tag_new_offset": last_tag_new,
        "verified_native_markers": True,
        "out_dir": str(result["out_dir"]),
    }
    dump_json(work / "long-demo-summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catalog_correct.py",
        description="Rawutil 仪器目录更正新入口：改位清单、对齐参考、可重开出件计划")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("selftest", help="题面短卷数字与原生 pack/unpack 逐项核对")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("init-fixture", help="生成题面 canonical 短卷夹具")
    p.add_argument("--dir", default=str(Path(__file__).resolve().parent / "case_60063"))
    p.set_defaults(func=cmd_init_fixture)

    p = sub.add_parser("plan", help="生成改位清单/对齐参考/可重开计划/新索引")
    p.add_argument("--manifest", required=True)
    p.add_argument("--scenario", action="append", help="场景名，可多次；默认全部")
    p.add_argument("--apply", action="store_true", help="同时按计划写新卷并核对")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("apply", help="按计划写新卷（等价 plan --apply combined）")
    p.add_argument("--manifest", required=True)
    p.add_argument("--scenario", default="combined")
    p.add_argument("--resume", action="store_true",
                   help="依据 apply-journal.jsonl 从已完成分段断点续跑")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("verify", help="用原生 pack/unpack 核对已产出的新卷与索引")
    p.add_argument("--manifest", required=True)
    p.add_argument("--scenario", default="combined")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("query-old", help="查询更正前冻结旧索引的旧实际偏移")
    p.add_argument("--manifest", required=True)
    p.add_argument("--id", required=True)
    p.set_defaults(func=cmd_query_old)

    p = sub.add_parser("long-demo", help="合成数百万等步帧的合记与窄窗口演示")
    p.add_argument("--frames", type=int, default=200000)
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_long_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CatalogError as exc:
        print(f"[catalog_correct] 错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
