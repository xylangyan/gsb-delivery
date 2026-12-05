# -*- coding: utf-8 -*-
"""Branch-wise layer selection publishing over saved Louvain layers.

This module sits next to :func:`community.partition_at_level` and
:func:`community.induced_graph`.  The archived Louvain result is a saved
dendrogram (a list of level dictionaries, exactly the format consumed by
``partition_at_level``); publishing never retrains Louvain.

A *签发选择* (issuance selection) names output items in one of two ways:

* a saved layer group, ``(level, group)`` / ``"L1#0"`` — the item stands for
  every original device below that tree node;
* an original device, ``"DEV:A"`` / ``"device=A"`` — the item is that single
  device.

A valid selection is a cut across the dendrogram branches: the selected items
must be pairwise disjoint and together cover every original device exactly
once.  Selecting a group together with one of its descendant groups on the
same branch raises :class:`SelectionConflict` instead of silently counting an
original device twice.

The published graph is an ordinary :class:`networkx.Graph` whose nodes are
level-qualified item keys (so ``"L1#0"`` and ``"L0#0"`` are different
items even though both are group number 0).  Every original undirected entry
is aggregated exactly once into one output edge (original self-loops are
counted as self-loops), and every output edge keeps the ids of the original
entries that produced it for traceability.

The :class:`BranchPublication` helper keeps the previous aggregate cache and
only reloads the original entries touching a branch that is expanded, so a
large-graph duty run can unfold one branch without rescanning unrelated
entries or rerunning grouping.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import networkx as nx

from .community_louvain import induced_graph, partition_at_level

__all__ = [
    "BranchPublishError",
    "UnknownItemError",
    "SelectionConflict",
    "IncompleteSelection",
    "OriginalEdge",
    "ItemRef",
    "ResolvedItem",
    "PairAgg",
    "Archive",
    "BranchView",
    "BranchPublication",
    "parse_item_spec",
    "spec_label",
    "canonical_pair",
    "label_sort_key",
    "build_view",
    "crosscheck_level",
    "write_release",
    "load_release_provenance",
]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BranchPublishError(Exception):
    """Base class for branch publishing problems."""


class UnknownItemError(BranchPublishError):
    """A requested level, group or device is not present in the archive."""


class SelectionConflict(BranchPublishError):
    """Selected items overlap on the same dendrogram branch.

    ``reports`` is a list of plain dictionaries describing every overlapping
    pair, suitable for JSON serialization.
    """

    def __init__(self, reports: List[Dict[str, Any]]):
        self.reports = reports
        lines = ["签发选择存在同一路径上的重叠项，原设备会被重复计入："]
        for report in reports:
            lines.append(
                "  - {a} 与 {b}（关系 {relation}）共同覆盖原设备：{overlap}".format(
                    a=report["item_a"],
                    b=report["item_b"],
                    relation=report["relation"],
                    overlap=", ".join(str(d) for d in report["overlap_devices"]),
                )
            )
        super().__init__("\n".join(lines))


class IncompleteSelection(BranchPublishError):
    """The selected items do not cover every original device."""

    def __init__(self, missing: Sequence[Any], resolved: Sequence["ResolvedItem"]):
        self.missing = list(missing)
        self.resolved = list(resolved)
        super().__init__(
            "签发选择未覆盖全部原设备，缺少 {n} 个：{devices}".format(
                n=len(self.missing),
                devices=", ".join(str(d) for d in self.missing[:20])
                + (" ..." if len(self.missing) > 20 else ""),
            )
        )


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OriginalEdge:
    """One preserved original undirected pairing entry.

    Each archive line/entry has a stable ``edge_id`` and contributes exactly
    once to a publication.  A self-loop has ``u == v`` and is still counted.
    """

    edge_id: str
    u: Any
    v: Any
    weight: Any = 1
    order: int = 0

    @property
    def is_self_loop(self) -> bool:
        return self.u == self.v

    def to_dict(self) -> Dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "u": self.u,
            "v": self.v,
            "weight": self.weight,
            "is_self_loop": self.is_self_loop,
        }


@dataclass(frozen=True)
class ItemRef:
    """A named issuance item.

    Layer items name a saved level and the group label at that level.
    Device items name one original device directly.
    """

    kind: str  # "layer" | "device"
    level: Optional[int] = None
    group: Any = None
    device: Any = None

    @property
    def key(self) -> str:
        if self.kind == "layer":
            return "L{level}#{group}".format(level=self.level, group=self.group)
        return "DEV:{device}".format(device=self.device)

    @property
    def label(self) -> str:
        return self.key


@dataclass
class ResolvedItem:
    """An :class:`ItemRef` resolved against an archive's saved layers."""

    ref: ItemRef
    members: frozenset
    child_keys: List[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return self.ref.key

    @property
    def label(self) -> str:
        return self.ref.label

    @property
    def kind(self) -> str:
        return self.ref.kind

    @property
    def level(self) -> Optional[int]:
        return self.ref.level

    @property
    def group(self) -> Any:
        return self.ref.group

    @property
    def device(self) -> Any:
        return self.ref.device

    def to_dict(self) -> Dict[str, Any]:
        return {
            "item_key": self.key,
            "item_label": self.ref.label,
            "kind": self.kind,
            "level": self.level,
            "group": self.group,
            "device": self.device,
            "member_count": len(self.members),
            "member_devices": sorted(self.members, key=label_sort_key),
        }


@dataclass
class PairAgg:
    """Aggregated weight and provenance for one finished output edge."""

    pair: Tuple[str, str]
    weight: Any
    sources: List[OriginalEdge]
    output_edge_id: Optional[str] = None

    @property
    def is_self_loop(self) -> bool:
        return self.pair[0] == self.pair[1]

    @property
    def source_edge_ids(self) -> List[str]:
        return [edge.edge_id for edge in self.sources]


# ---------------------------------------------------------------------------
# Spec parsing helpers
# ---------------------------------------------------------------------------

_LAYER_SPEC_RE = re.compile(
    r"^\s*L\s*(?P<level>\d+)\s*[#:/.]\s*(?P<group>[^#:/.\s]+)\s*$",
    re.IGNORECASE,
)
_LEVEL_GROUP_RE = re.compile(
    r"^\s*level\s*[=:]\s*(?P<level>\d+)\s*[,;\s]*\s*group\s*[=:]\s*"
    r"(?P<group>[^,\s;]+)\s*$",
    re.IGNORECASE,
)
_DEVICE_SPEC_RE = re.compile(
    r"^\s*(?:DEV|DEVICE|设备)\s*[=:#]\s*(?P<device>.+?)\s*$",
    re.IGNORECASE,
)


def _coerce_label(value: Any) -> Any:
    """Turn digit-only JSON object keys / labels back into ints."""
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    return value


def label_sort_key(value: Any) -> Tuple[int, str]:
    """Sort group/device labels with numeric labels before textual ones."""
    if isinstance(value, int) and not isinstance(value, bool):
        return (0, str(value))
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return (0, str(int(value.strip())))
    return (1, str(value))


def canonical_pair(key_a: str, key_b: str) -> Tuple[str, str]:
    """Canonical unordered pair key; self-loops stay ``(k, k)``."""
    return tuple(sorted((key_a, key_b)))  # type: ignore[return-value]


def spec_label(spec: Any) -> str:
    """Return the canonical parseable string for a request spec."""
    ref = parse_item_spec(spec)
    return ref.key


def parse_item_spec(spec: Any, devices: Optional[Sequence[Any]] = None) -> ItemRef:
    """Parse a issuance item specification.

    Accepted forms:

    * :class:`ItemRef`;
    * ``(level, group)`` / ``[level, group]`` for a saved layer group;
    * ``{"level": 1, "group": 0}`` or ``{"device": "A"}`` mappings;
    * ``"L1#0"``, ``"L1:0"``, ``"L1/0"`` (level-qualified group);
    * ``"level=1,group=0"``;
    * ``"DEV:A"``, ``"device=A"``, ``"设备:A"``;
    * a bare device id (e.g. ``"A"``) when ``devices`` lists archive devices.

    Group tokens that are digits are parsed as integers so ``"L0#0"`` and
    ``"L1#0"`` remain distinct level-qualified items.
    """
    if isinstance(spec, ItemRef):
        return spec

    if isinstance(spec, (tuple, list)):
        if len(spec) == 2 and isinstance(spec[0], int) and not isinstance(spec[0], bool):
            return ItemRef(kind="layer", level=int(spec[0]), group=_coerce_label(spec[1]))
        raise UnknownItemError("无法识别的层组规格（需要 (level, group)）：{0!r}".format(spec))

    if isinstance(spec, dict):
        if "device" in spec and spec["device"] is not None:
            return ItemRef(kind="device", device=spec["device"])
        if "level" in spec and "group" in spec:
            return ItemRef(
                kind="layer",
                level=int(spec["level"]),
                group=_coerce_label(spec["group"]),
            )
        if spec.get("kind") == "layer" and "level" in spec:
            return ItemRef(
                kind="layer",
                level=int(spec["level"]),
                group=_coerce_label(spec.get("group")),
            )
        if spec.get("kind") == "device":
            return ItemRef(kind="device", device=spec.get("device"))
        raise UnknownItemError("无法识别的规格字典：{0!r}".format(spec))

    if not isinstance(spec, str):
        raise UnknownItemError("不支持的签发项规格类型 {0}: {1!r}".format(type(spec), spec))

    text = spec.strip()

    match = _LAYER_SPEC_RE.match(text)
    if match:
        return ItemRef(
            kind="layer",
            level=int(match.group("level")),
            group=_coerce_label(match.group("group")),
        )

    match = _LEVEL_GROUP_RE.match(text)
    if match:
        return ItemRef(
            kind="layer",
            level=int(match.group("level")),
            group=_coerce_label(match.group("group")),
        )

    match = _DEVICE_SPEC_RE.match(text)
    if match:
        return ItemRef(kind="device", device=match.group("device"))

    if devices is not None and text in [str(d) for d in devices]:
        # Match the actual typed device id (int devices compare equal to str
        # after our coercion rules only when the archive itself used ints;
        # callers normally pass the exact id through DEV: form).
        for device in devices:
            if str(device) == text:
                return ItemRef(kind="device", device=device)

    raise UnknownItemError(
        "无法识别的签发项 {0!r}；层组请用 'L<层>#<组号>'（如 'L1#0'），"
        "原设备请用 'DEV:<设备号>'（如 'DEV:A'）".format(spec)
    )


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------


class Archive:
    """A saved archive: original edge entries plus saved Louvain levels.

    Parameters
    ----------
    edges : list of OriginalEdge
        Preserved original pairings in their original entry order.
    dendrogram : list of dict
        Saved level dictionaries in ``partition_at_level`` format: level 0
        maps original devices to bottom groups; level ``i`` (``i >= 1``) maps
        level ``i-1`` group labels to level ``i`` group labels.
    name : str
        Archive name used in manifests/reports.
    """

    def __init__(
        self,
        edges: Sequence[OriginalEdge],
        dendrogram: Sequence[Dict[Any, Any]],
        name: str = "archive",
        source: Optional[str] = None,
    ):
        self.name = name
        self.source = source
        self.edges: List[OriginalEdge] = list(edges)
        self.dendrogram: List[Dict[Any, Any]] = [dict(level) for level in dendrogram]
        self.edge_by_id: Dict[str, OriginalEdge] = {e.edge_id: e for e in self.edges}
        self._members_cache: Dict[Tuple[int, Any], frozenset] = {}
        self._device_edge_index: Dict[Any, List[str]] = {}
        self.load_count = 0
        self.loaded_edge_ids: List[str] = []
        self._validate_and_index()

    # -- loading -----------------------------------------------------------

    @classmethod
    def load(cls, path: str | Path, name: Optional[str] = None) -> "Archive":
        """Load an archive directory containing ``edges.jsonl``/``levels.json``.

        ``edges.jsonl`` has one JSON record per original entry:
        ``{"edge_id": "E01", "u": "A", "v": "A", "weight": 2}``.
        ``levels.json`` is either the dendrogram list of dictionaries or a
        ``{"dendrogram": [[[node, com], ...], ...]}`` structure using
        ``[key, value]`` pairs so integer labels survive JSON.
        """
        directory = Path(path)
        edges_path = directory / "edges.jsonl"
        levels_path = directory / "levels.json"
        if not edges_path.is_file():
            raise BranchPublishError("缺少原边记录文件：{0}".format(edges_path))
        if not levels_path.is_file():
            raise BranchPublishError("缺少已保存层字典：{0}".format(levels_path))

        edges: List[OriginalEdge] = []
        with edges_path.open("r", encoding="utf-8") as handle:
            for order, line in enumerate(handle):
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                edge_id = str(record.get("edge_id") or "E{0:04d}".format(order + 1))
                if "u" not in record or "v" not in record:
                    raise BranchPublishError("edges.jsonl 第 {0} 行缺少 u/v".format(order + 1))
                edges.append(
                    OriginalEdge(
                        edge_id=edge_id,
                        u=record["u"],
                        v=record["v"],
                        weight=record.get("weight", 1),
                        order=record.get("order", order),
                    )
                )

        raw_levels = json.loads(levels_path.read_text(encoding="utf-8"))
        if isinstance(raw_levels, dict):
            for key in ("dendrogram", "levels", "partitions"):
                if key in raw_levels:
                    raw_levels = raw_levels[key]
                    break
            else:
                raise BranchPublishError(
                    "levels.json 应为层字典列表，或含 dendrogram/levels 键的对象"
                )
        dendrogram = [_load_level_dict(level, index) for index, level in enumerate(raw_levels)]

        archive_name = name or directory.name
        return cls(edges, dendrogram, name=archive_name)

    # -- validation / indexing --------------------------------------------

    def _validate_and_index(self) -> None:
        if not self.dendrogram:
            raise BranchPublishError("层字典为空：至少需要一层（底层分组）")
        bottom = self.dendrogram[0]
        if not bottom:
            raise BranchPublishError("底层字典为空")
        self.devices: List[Any] = list(bottom.keys())
        self.device_set = frozenset(self.devices)

        for edge in self.edges:
            for endpoint in (edge.u, edge.v):
                if endpoint not in self.device_set:
                    raise BranchPublishError(
                        "原边 {0} 的端点 {1!r} 不在底层分组字典中".format(edge.edge_id, endpoint)
                    )

        for edge in self.edges:
            self._device_edge_index.setdefault(edge.u, []).append(edge.edge_id)
            if edge.v != edge.u:
                self._device_edge_index.setdefault(edge.v, []).append(edge.edge_id)

    def level_partition(self, level: int) -> Dict[Any, Any]:
        """Cumulative device->group partition at ``level`` (reuses the library)."""
        return partition_at_level(self.dendrogram, level)

    def to_networkx_graph(self, weight: str = "weight") -> nx.Graph:
        """Build an undirected NetworkX graph from the preserved entries.

        Entries between the same endpoint pair are summed into one weighted
        edge (each entry still contributed once at the archive level).
        """
        graph = nx.Graph()
        graph.add_nodes_from(self.devices)
        totals: Dict[Tuple[Any, Any], Any] = {}
        for edge in self.edges:
            pair = tuple(sorted((edge.u, edge.v), key=label_sort_key))
            totals[pair] = totals.get(pair, 0) + edge.weight
        for (u, v), total in totals.items():
            graph.add_edge(u, v, **{weight: total})
        return graph

    # -- tree navigation ---------------------------------------------------

    def members_of_group(self, level: int, group: Any) -> frozenset:
        """Return the original devices under saved group ``(level, group)``."""
        cache_key = (level, group)
        cached = self._members_cache.get(cache_key)
        if cached is not None:
            return cached

        if not (0 <= level < len(self.dendrogram)):
            raise UnknownItemError(
                "层号 {0} 超出已保存范围 0..{1}".format(level, len(self.dendrogram) - 1)
            )

        if level == 0:
            if group not in set(self.dendrogram[0].values()):
                raise UnknownItemError("底层组号 {0!r} 不存在".format(group))
            members = frozenset(
                device for device, com in self.dendrogram[0].items() if com == group
            )
        else:
            merge = self.dendrogram[level]
            if group not in set(merge.values()):
                raise UnknownItemError(
                    "第 {0} 层组号 {1!r} 不存在（该层组号取值：{2}）".format(
                        level, group, sorted(set(merge.values()), key=label_sort_key)
                    )
                )
            members = frozenset()
            for child_label, parent_label in merge.items():
                if parent_label == group:
                    members |= self.members_of_group(level - 1, child_label)

        self._members_cache[cache_key] = members
        return members

    def child_refs(self, ref: ItemRef, target_level: Optional[int] = None) -> List[ItemRef]:
        """Direct (or target-level) descendant items of a layer item.

        For a level-0 group the children are its original device items.
        For ``target_level`` below ``ref.level`` the descendant groups at
        that exact level are returned (a branch cut one or more layers down).
        """
        if ref.kind != "layer":
            raise BranchPublishError("原设备项 {0} 已是最小出项，不能继续展开".format(ref.key))
        if ref.level is None or ref.group is None:
            raise BranchPublishError("层组规格缺少层/组号：{0}".format(ref))

        if target_level is None and ref.level == 0:
            return [
                ItemRef(kind="device", device=device)
                for device in sorted(self.members_of_group(0, ref.group), key=label_sort_key)
            ]

        if target_level is None:
            target_level = ref.level - 1
        if target_level > ref.level:
            raise BranchPublishError(
                "展开目标层 {0} 不能粗于当前层 {1}".format(target_level, ref.level)
            )
        if target_level < 0:
            raise BranchPublishError("目标层号不能为负：{0}".format(target_level))

        if target_level == 0 and ref.level == 0:
            return [
                ItemRef(kind="device", device=device)
                for device in sorted(self.members_of_group(0, ref.group), key=label_sort_key)
            ]

        current_labels = {ref.group}
        for level in range(ref.level, target_level, -1):
            merge = self.dendrogram[level]
            next_labels = {
                child
                for child, parent in merge.items()
                if parent in current_labels
            }
            if not next_labels:
                raise BranchPublishError(
                    "L{0}#{1} 到第 {2} 层没有可展开的子组".format(
                        ref.level, ref.group, target_level
                    )
                )
            current_labels = next_labels

        if target_level == 0:
            return [
                ItemRef(kind="layer", level=0, group=label)
                for label in sorted(current_labels, key=label_sort_key)
            ]
        return [
            ItemRef(kind="layer", level=target_level, group=label)
            for label in sorted(current_labels, key=label_sort_key)
        ]

    # -- resolution / validation -------------------------------------------

    def resolve(self, spec: Any) -> ResolvedItem:
        ref = parse_item_spec(spec, devices=self.devices)
        if ref.kind == "device":
            if ref.device not in self.device_set:
                raise UnknownItemError("原设备号 {0!r} 不在档案中".format(ref.device))
            return ResolvedItem(ref=ref, members=frozenset([ref.device]))
        members = self.members_of_group(ref.level, ref.group)  # type: ignore[arg-type]
        children = [child.key for child in self.child_refs(ref)]
        return ResolvedItem(ref=ref, members=members, child_keys=children)

    def resolve_selection(
        self, specs: Sequence[Any], require_full_cover: bool = True
    ) -> List[ResolvedItem]:
        """Resolve specs and enforce the no-overlap / full-cover contract."""
        if not specs:
            raise BranchPublishError("签发选择为空：至少点名一个层组或原设备")
        items = [self.resolve(spec) for spec in specs]
        reports: List[Dict[str, Any]] = []

        seen_keys: Dict[str, ResolvedItem] = {}
        for item in items:
            if item.key in seen_keys:
                other = seen_keys[item.key]
                reports.append(
                    _conflict_report(other, item, sorted(item.members, key=label_sort_key))
                )
            else:
                seen_keys[item.key] = item

        for index in range(len(items)):
            for later in items[index + 1 :]:
                earlier = items[index]
                overlap = earlier.members & later.members
                if overlap:
                    reports.append(
                        _conflict_report(
                            earlier, later, sorted(overlap, key=label_sort_key)
                        )
                    )

        if reports:
            raise SelectionConflict(reports)

        covered = frozenset().union(*(item.members for item in items))
        missing = [d for d in self.devices if d not in covered]
        if require_full_cover and missing:
            raise IncompleteSelection(missing, items)
        return items

    # -- selective original-edge access (branch expansion) ---------------

    def touching_edge_ids(self, devices: Iterable[Any]) -> List[str]:
        """Return stable edge ids having at least one endpoint in ``devices``.

        Uses the device -> entry index, so expansion does not scan unrelated
        original entries.  Result is in original entry order.
        """
        wanted = set(devices)
        ids = set()
        for device in wanted:
            ids.update(self._device_edge_index.get(device, ()))
        order = {edge.edge_id: edge.order for edge in self.edges}
        return sorted(ids, key=lambda eid: (order.get(eid, 0), eid))

    def load_entries(self, edge_ids: Iterable[str]) -> List[OriginalEdge]:
        """Fetch original entries by id and count them as store reads."""
        result: List[OriginalEdge] = []
        for edge_id in edge_ids:
            edge = self.edge_by_id.get(str(edge_id))
            if edge is None:
                raise UnknownItemError("原边入口 {0} 不存在".format(edge_id))
            result.append(edge)
            self.load_count += 1
            self.loaded_edge_ids.append(edge.edge_id)
        return result

    def reset_read_counter(self) -> None:
        self.load_count = 0
        self.loaded_edge_ids = []


def _load_level_dict(level: Any, index: int) -> Dict[Any, Any]:
    if isinstance(level, dict):
        return {_coerce_label(key): _coerce_label(value) for key, value in level.items()}
    if isinstance(level, list):
        return {_coerce_label(key): _coerce_label(value) for key, value in level}
    raise BranchPublishError("levels.json 第 {0} 层格式不支持：{1!r}".format(index, type(level)))


def _relation_between(a: ResolvedItem, b: ResolvedItem) -> str:
    if a.key == b.key:
        return "duplicate"
    if a.members == b.members:
        return "same_members"
    if a.members.issuperset(b.members):
        return "ancestor_descendant"
    if b.members.issuperset(a.members):
        return "descendant_ancestor"
    return "overlap"


def _conflict_report(
    a: ResolvedItem, b: ResolvedItem, overlap_devices: List[Any]
) -> Dict[str, Any]:
    relation = _relation_between(a, b)
    if relation == "ancestor_descendant":
        phrased = "{a} 是 {b} 的同路祖先组".format(a=a.key, b=b.key)
    elif relation == "descendant_ancestor":
        phrased = "{b} 是 {a} 的同路祖先组".format(a=a.key, b=b.key)
    elif relation == "duplicate":
        phrased = "同一出项被重复点名"
    elif relation == "same_members":
        phrased = "两个不同出项覆盖同一批原设备"
    else:
        phrased = "两个出项的成员集合相交"
    return {
        "relation": relation,
        "detail": phrased,
        "item_a": a.key,
        "item_b": b.key,
        "item_a_members": sorted(a.members, key=label_sort_key),
        "item_b_members": sorted(b.members, key=label_sort_key),
        "overlap_devices": overlap_devices,
    }


# ---------------------------------------------------------------------------
# Published view
# ---------------------------------------------------------------------------


class BranchView:
    """A finished branch-selection publication.

    Attributes
    ----------
    graph : networkx.Graph
        Nodes are level-qualified output item keys; edges carry aggregated
        ``weight`` plus provenance attributes.
    items : list of ResolvedItem
        Output items in request order; together they partition the devices.
    pairs : dict
        Mapping ``canonical_pair -> PairAgg``.
    """

    def __init__(
        self,
        archive: Archive,
        items: Sequence[ResolvedItem],
        pairs: Dict[Tuple[str, str], PairAgg],
        request_specs: Optional[Sequence[Any]] = None,
        release_name: Optional[str] = None,
    ):
        self.archive = archive
        self.items: List[ResolvedItem] = list(items)
        self.item_by_key: Dict[str, ResolvedItem] = {item.key: item for item in self.items}
        self.pairs: Dict[Tuple[str, str], PairAgg] = dict(pairs)
        self.request_specs = list(request_specs) if request_specs is not None else [
            item.key for item in self.items
        ]
        self.release_name = release_name
        self._assign_edge_ids()
        self.graph = self._build_graph()

    def _assign_edge_ids(self) -> None:
        for index, pair in enumerate(sorted(self.pairs.keys()), start=1):
            self.pairs[pair].output_edge_id = "OE{0:03d}".format(index)

    def _build_graph(self) -> nx.Graph:
        graph = nx.Graph()
        for item in self.items:
            graph.add_node(
                item.key,
                item_key=item.key,
                item_label=item.label,
                kind=item.kind,
                level="" if item.level is None else str(item.level),
                group="" if item.group is None else str(item.group),
                device="" if item.device is None else str(item.device),
                members=";".join(str(d) for d in sorted(item.members, key=label_sort_key)),
                member_count=len(item.members),
            )
        for pair in sorted(self.pairs.keys()):
            agg = self.pairs[pair]
            graph.add_edge(
                pair[0],
                pair[1],
                weight=agg.weight,
                output_edge_id=agg.output_edge_id,
                source_edge_ids=";".join(agg.source_edge_ids),
                source_count=len(agg.sources),
                is_self_loop=agg.is_self_loop,
            )
        return graph

    # -- tables -------------------------------------------------------------

    def owner_map(self) -> Dict[Any, str]:
        owner: Dict[Any, str] = {}
        for item in self.items:
            for device in item.members:
                owner[device] = item.key
        return owner

    def device_rows(self, release: str = "") -> List[Dict[str, Any]]:
        owner = self.owner_map()
        rows: List[Dict[str, Any]] = []
        for device in self.archive.devices:
            item_key = owner.get(device)
            item = self.item_by_key.get(item_key) if item_key else None
            rows.append(
                {
                    "release": release or self.release_name or "",
                    "device": device,
                    "output_item": item_key or "",
                    "item_label": item.label if item else "",
                    "item_kind": item.kind if item else "",
                    "level": "" if item is None or item.level is None else item.level,
                    "group": "" if item is None or item.group is None else item.group,
                    "item_members": ";".join(
                        str(d) for d in sorted(item.members, key=label_sort_key)
                    )
                    if item
                    else "",
                }
            )
        return rows

    def edge_rows(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for pair in sorted(self.pairs.keys()):
            agg = self.pairs[pair]
            rows.append(
                {
                    "output_edge_id": agg.output_edge_id,
                    "item_a": pair[0],
                    "item_b": pair[1],
                    "is_self_loop": str(agg.is_self_loop).lower(),
                    "weight": agg.weight,
                    "source_count": len(agg.sources),
                    "source_edge_ids": ";".join(agg.source_edge_ids),
                    "source_entries_json": json.dumps(
                        [edge.to_dict() for edge in agg.sources],
                        ensure_ascii=False,
                        sort_keys=False,
                    ),
                }
            )
        return rows

    # -- traceability -------------------------------------------------------

    def find_pair(self, item_a: str, item_b: str) -> Optional[PairAgg]:
        return self.pairs.get(canonical_pair(item_a, item_b))

    def trace(
        self,
        output_edge_id: Optional[str] = None,
        item_a: Optional[str] = None,
        item_b: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Trace one finished edge/self-loop back to its original entries."""
        agg: Optional[PairAgg] = None
        if output_edge_id is not None:
            for candidate in self.pairs.values():
                if candidate.output_edge_id == str(output_edge_id):
                    agg = candidate
                    break
            if agg is None:
                raise UnknownItemError("成品边号 {0} 不存在".format(output_edge_id))
        elif item_a is not None and item_b is not None:
            agg = self.find_pair(str(item_a), str(item_b))
            if agg is None:
                raise UnknownItemError(
                    "成品边 {0}—{1} 不在本出刊中".format(item_a, item_b)
                )
        else:
            raise BranchPublishError("请提供 output_edge_id 或 item_a/item_b")

        return {
            "output_edge_id": agg.output_edge_id,
            "item_a": agg.pair[0],
            "item_b": agg.pair[1],
            "is_self_loop": agg.is_self_loop,
            "published_weight": agg.weight,
            "original_entries": [edge.to_dict() for edge in agg.sources],
            "original_weight_sum": sum((edge.weight for edge in agg.sources), 0),
        }

    def provenance_audit(self) -> Dict[str, Any]:
        """Check every original entry appears in exactly one output edge."""
        seen: List[str] = []
        for pair in sorted(self.pairs.keys()):
            seen.extend(self.pairs[pair].source_edge_ids)
        expected = [edge.edge_id for edge in self.archive.edges]
        seen_counts = {eid: seen.count(eid) for eid in set(seen)}
        missing = [eid for eid in expected if seen_counts.get(eid, 0) == 0]
        duplicated = {eid: count for eid, count in seen_counts.items() if count > 1}
        return {
            "archive_edge_count": len(expected),
            "source_reference_count": len(seen),
            "each_original_edge_exactly_once": seen_counts == {eid: 1 for eid in expected},
            "missing_edge_ids": missing,
            "duplicated_edge_ids": duplicated,
            "output_edge_count": len(self.pairs),
        }

    def weight_totals(self) -> Dict[str, Any]:
        original_total = sum((edge.weight for edge in self.archive.edges), 0)
        published_total = sum((agg.weight for agg in self.pairs.values()), 0)
        return {
            "original_weight_total": original_total,
            "published_weight_total": published_total,
            "weight_conserved": original_total == published_total,
        }

    # -- serialization ------------------------------------------------------

    def write_release(self, out_dir: str | Path, name: Optional[str] = None) -> Dict[str, Path]:
        return write_release(self, out_dir, name=name or self.release_name)


# ---------------------------------------------------------------------------
# Build a view from an explicit selection
# ---------------------------------------------------------------------------


def _accumulate(
    archive: Archive, items: Sequence[ResolvedItem], edges: Optional[Sequence[OriginalEdge]] = None
) -> Dict[Tuple[str, str], PairAgg]:
    owner: Dict[Any, str] = {}
    for item in items:
        for device in item.members:
            owner[device] = item.key
    pairs: Dict[Tuple[str, str], PairAgg] = {}
    for edge in edges if edges is not None else archive.edges:
        pair = canonical_pair(owner[edge.u], owner[edge.v])
        agg = pairs.get(pair)
        if agg is None:
            agg = PairAgg(pair=pair, weight=0, sources=[])
            pairs[pair] = agg
        agg.weight = agg.weight + edge.weight
        agg.sources.append(edge)
    return pairs


def build_view(
    archive: Archive,
    specs: Sequence[Any],
    require_full_cover: bool = True,
    release_name: Optional[str] = None,
) -> BranchView:
    """Validate ``specs`` and aggregate one branch-selection publication.

    Raises :class:`SelectionConflict` / :class:`IncompleteSelection` /
    :class:`UnknownItemError` when the request cannot be issued.
    """
    items = archive.resolve_selection(specs, require_full_cover=require_full_cover)
    pairs = _accumulate(archive, items)
    labels = [spec_label(spec) for spec in specs]
    return BranchView(
        archive,
        items,
        pairs,
        request_specs=labels,
        release_name=release_name,
    )


# ---------------------------------------------------------------------------
# Incremental branch expansion
# ---------------------------------------------------------------------------


class BranchPublication:
    """A mutable issuance frontier with a reusable aggregate cache.

    Start from any valid complete selection (often the whole top level), then
    call :meth:`expand_one` to replace one selected branch by finer groups.
    Output edges unrelated to the expanded branch keep their cached aggregate
    and provenance; only original entries touching the branch devices are
    fetched again via the archive device index.
    """

    def __init__(
        self,
        archive: Archive,
        specs: Sequence[Any],
        require_full_cover: bool = True,
    ):
        self.archive = archive
        self.request_specs: List[str] = [spec_label(spec) for spec in specs]
        self.items: List[ResolvedItem] = archive.resolve_selection(
            self.request_specs, require_full_cover=require_full_cover
        )
        self._pairs: Dict[Tuple[str, str], PairAgg] = _accumulate(archive, self.items)
        self.expansion_reports: List[Dict[str, Any]] = []

    @classmethod
    def from_top_level(cls, archive: Archive, level: Optional[int] = None) -> "BranchPublication":
        """Convenience: select every group at the saved top (or given) level."""
        top_level = len(archive.dendrogram) - 1 if level is None else level
        if top_level == 0:
            groups = sorted(set(archive.dendrogram[0].values()), key=label_sort_key)
        else:
            groups = sorted(
                set(archive.dendrogram[top_level].values()), key=label_sort_key
            )
        specs = [ItemRef(kind="layer", level=top_level, group=group) for group in groups]
        return cls(archive, specs)

    def snapshot(self, release_name: Optional[str] = None) -> BranchView:
        return BranchView(
            self.archive,
            self.items,
            self._pairs,
            request_specs=self.request_specs,
            release_name=release_name,
        )

    def full_view(self) -> BranchView:
        """Rebuild the current selection from every original entry (audit)."""
        return build_view(self.archive, self.request_specs)

    def expand_one(
        self, item_key: str, target_level: Optional[int] = None
    ) -> Tuple[BranchView, Dict[str, Any]]:
        """Replace selected item ``item_key`` by its descendant groups.

        Returns the new :class:`BranchView` and a JSON-serializable report
        describing what was read and which cached edges were reused.
        """
        index = next(
            (i for i, item in enumerate(self.items) if item.key == item_key), None
        )
        if index is None:
            raise UnknownItemError("当前出刊中没有出项 {0}".format(item_key))
        old_item = self.items[index]
        if old_item.kind != "layer":
            raise BranchPublishError(
                "原设备项 {0} 是最细出项，不能展开".format(item_key)
            )

        replacement_refs = self.archive.child_refs(old_item.ref, target_level)
        replacement_keys = [ref.key for ref in replacement_refs]

        new_specs = list(self.request_specs)
        new_specs[index : index + 1] = replacement_keys
        new_items = self.archive.resolve_selection(new_specs, require_full_cover=True)

        branch_devices = frozenset(old_item.members)
        touching_ids = self.archive.touching_edge_ids(branch_devices)
        self.archive.reset_read_counter()
        entries = self.archive.load_entries(touching_ids)
        entries_read = self.archive.load_count

        old_key = old_item.key
        removed_pairs = [pair for pair in self._pairs if old_key in pair]
        reused_pairs = [pair for pair in self._pairs if old_key not in pair]
        reused_snapshot = [
            {
                "item_a": pair[0],
                "item_b": pair[1],
                "weight": self._pairs[pair].weight,
                "source_edge_ids": self._pairs[pair].source_edge_ids,
            }
            for pair in sorted(reused_pairs)
        ]
        for pair in removed_pairs:
            del self._pairs[pair]

        owner: Dict[Any, str] = {}
        for item in new_items:
            for device in item.members:
                owner[device] = item.key

        recomputed_pairs: List[Tuple[str, str]] = []
        for edge in entries:
            pair = canonical_pair(owner[edge.u], owner[edge.v])
            agg = self._pairs.get(pair)
            if agg is None:
                agg = PairAgg(pair=pair, weight=0, sources=[])
                self._pairs[pair] = agg
                recomputed_pairs.append(pair)
            agg.weight = agg.weight + edge.weight
            agg.sources.append(edge)

        self.request_specs = new_specs
        self.items = new_items
        view = self.snapshot()

        report = {
            "expanded_item": old_key,
            "expanded_level": old_item.level,
            "branch_device_count": len(branch_devices),
            "target_level": target_level
            if target_level is not None
            else (old_item.level - 1 if old_item.level is not None else None),
            "replacement_items": replacement_keys,
            "replacement_member_counts": [
                len(next(item for item in new_items if item.key == key).members)
                for key in replacement_keys
            ],
            "total_original_entries": len(self.archive.edges),
            "original_entries_read_for_branch": entries_read,
            "touching_edge_ids": touching_ids,
            "entries_not_read": len(self.archive.edges) - entries_read,
            "removed_output_pairs": [list(pair) for pair in sorted(removed_pairs)],
            "reused_output_pairs": reused_snapshot,
            "recomputed_output_pairs": [list(pair) for pair in sorted(recomputed_pairs)],
            "store_read_counter_total": self.archive.load_count,
        }
        self.expansion_reports.append(report)
        return view, report


# ---------------------------------------------------------------------------
# Whole-level cross-check against partition_at_level + induced_graph
# ---------------------------------------------------------------------------


def crosscheck_level(
    archive: Archive, level: int, weight: str = "weight"
) -> Dict[str, Any]:
    """Cross-check a whole-level selection against the legacy two functions.

    Builds ``partition_at_level(archive.dendrogram, level)`` then
    ``induced_graph(partition, archive.to_networkx_graph())`` and compares its
    weighted edges (self-loops included) with the branch view that selects
    every group of that level.
    """
    partition = partition_at_level(archive.dendrogram, level)
    groups = sorted(set(partition.values()), key=label_sort_key)
    specs = [ItemRef(kind="layer", level=level, group=group) for group in groups]
    view = build_view(archive, specs)

    source_graph = archive.to_networkx_graph(weight=weight)
    induced = induced_graph(partition, source_graph, weight=weight)

    induced_edges: Dict[str, Any] = {}
    for node_a, node_b, data in induced.edges(data=True):
        pair = tuple(sorted((node_a, node_b), key=label_sort_key))
        induced_edges["{0}|{1}".format(pair[0], pair[1])] = data.get(weight, 1)

    branch_edges: Dict[str, Any] = {}
    for node_a, node_b, data in view.graph.edges(data=True):
        item_a = view.item_by_key[node_a]
        item_b = view.item_by_key[node_b]
        pair = tuple(
            sorted((item_a.group, item_b.group), key=label_sort_key)
        )
        branch_edges["{0}|{1}".format(pair[0], pair[1])] = data[weight]

    differences: List[Dict[str, Any]] = []
    for key in sorted(set(induced_edges) | set(branch_edges)):
        left = induced_edges.get(key)
        right = branch_edges.get(key)
        if left is None or right is None or not _weights_equal(left, right):
            differences.append(
                {"edge": key, "induced_graph_weight": left, "branch_view_weight": right}
            )

    induced_nodes = sorted(induced.nodes(), key=label_sort_key)
    branch_groups = sorted((item.group for item in view.items), key=label_sort_key)
    node_match = induced_nodes == branch_groups

    return {
        "level": level,
        "matches_partition_at_level_and_induced_graph": not differences and node_match,
        "node_match": node_match,
        "induced_nodes": induced_nodes,
        "branch_groups": branch_groups,
        "induced_edge_count": len(induced_edges),
        "branch_edge_count": len(branch_edges),
        "induced_edges": induced_edges,
        "branch_edges": branch_edges,
        "differences": differences,
    }


def _weights_equal(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) <= 1e-12 * max(1.0, abs(float(left)), abs(float(right)))
    return left == right


# ---------------------------------------------------------------------------
# Release writing (GraphML + tables + manifest)
# ---------------------------------------------------------------------------

_DEVICE_HEADER = [
    "release",
    "device",
    "output_item",
    "item_label",
    "item_kind",
    "level",
    "group",
    "item_members",
]
_EDGE_HEADER = [
    "output_edge_id",
    "item_a",
    "item_b",
    "is_self_loop",
    "weight",
    "source_count",
    "source_edge_ids",
    "source_entries_json",
]
_ORIGINAL_HEADER = ["edge_id", "order", "u", "v", "weight", "is_self_loop"]


def _write_csv(path: Path, header: Sequence[str], rows: Sequence[Dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(header))
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in header})


def write_release(
    view: BranchView,
    out_dir: str | Path,
    name: Optional[str] = None,
    extra_manifest: Optional[Dict[str, Any]] = None,
) -> Dict[str, Path]:
    """Write the browsable graph, device table and edge provenance tables.

    Returns a mapping of artifact name -> path.
    """
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    release_name = name or view.release_name or directory.name

    graphml_path = directory / "published_graph.graphml"
    json_path = directory / "published_graph.json"
    device_csv = directory / "device_to_item.csv"
    edge_csv = directory / "edge_provenance.csv"
    original_csv = directory / "original_entries.csv"
    manifest_path = directory / "release_manifest.json"

    nx.write_graphml(view.graph, str(graphml_path))
    node_link = nx.node_link_data(view.graph)
    json_path.write_text(
        json.dumps(node_link, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    _write_csv(device_csv, _DEVICE_HEADER, view.device_rows(release=release_name))
    _write_csv(edge_csv, _EDGE_HEADER, view.edge_rows())
    _write_csv(
        original_csv,
        _ORIGINAL_HEADER,
        [edge.to_dict() | {"order": edge.order} for edge in view.archive.edges],
    )

    audit = view.provenance_audit()
    totals = view.weight_totals()
    manifest: Dict[str, Any] = {
        "release_name": release_name,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "tool": "community.branch_publish",
        "archive": {
            "name": view.archive.name,
            "edge_count": len(view.archive.edges),
            "device_count": len(view.archive.devices),
            "level_count": len(view.archive.dendrogram),
        },
        "request_specs": view.request_specs,
        "output_items": [item.to_dict() for item in view.items],
        "counts": {
            "output_items": len(view.items),
            "output_graph_nodes": view.graph.number_of_nodes(),
            "output_graph_edges": view.graph.number_of_edges(),
            "original_devices": len(view.archive.devices),
        },
        "weight_totals": totals,
        "provenance_audit": audit,
        "artifacts": {
            "graphml": "published_graph.graphml",
            "node_link_json": "published_graph.json",
            "device_to_item": "device_to_item.csv",
            "edge_provenance": "edge_provenance.csv",
            "original_entries": "original_entries.csv",
            "manifest": "release_manifest.json",
        },
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    return {
        "graphml": graphml_path,
        "node_link_json": json_path,
        "device_csv": device_csv,
        "edge_csv": edge_csv,
        "original_csv": original_csv,
        "manifest": manifest_path,
    }


def load_release_provenance(release_dir: str | Path) -> List[Dict[str, Any]]:
    """Load ``edge_provenance.csv`` rows as dictionaries (trace entry point)."""
    path = Path(release_dir) / "edge_provenance.csv"
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))
