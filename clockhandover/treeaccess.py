"""Metered access to pyfdt trees and clock-reference decoding.

All judgment logic reaches the DTB through :class:`TreeAccess`, so every node
or property touch is recorded by an :class:`AccessMeter`.  The local
countersign judgment therefore proves it never descends into unrelated
branches.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Iterator

from pyfdt.pyfdt import (
    FdtBlobParse,
    FdtNode,
    FdtProperty,
    FdtPropertyWords,
)

from .model import ReferenceItem, now_iso

REFERENCE_KINDS: dict[str, dict[str, str]] = {
    "clocks": {"cells_property": "#clock-cells", "label": "clock"},
}


class AccessMeter:
    """Records tree accesses performed by one judgment."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.entered_paths: set[str] = set()
        self.resolved_paths: list[str] = []

    def record(self, operation: str, **detail: Any) -> None:
        self.events.append({"op": operation, **detail})

    def enter(self, path: str) -> None:
        self.entered_paths.add(path)

    def summary(self) -> dict[str, Any]:
        child_inspections = sum(
            1 for event in self.events if event["op"] == "child_inspect"
        )
        return {
            "event_count": len(self.events),
            "child_inspections": child_inspections,
            "resolved_path_count": len(self.resolved_paths),
            "resolved_paths": list(dict.fromkeys(self.resolved_paths)),
            "entered_paths": sorted(self.entered_paths),
        }


class TreeAccess:
    """Thin metered wrapper around a parsed pyfdt ``Fdt``."""

    def __init__(self, fdt: Any, meter: AccessMeter | None = None,
                 label: str = "") -> None:
        self.fdt = fdt
        self.meter = meter or AccessMeter()
        self.label = label

    @classmethod
    def from_dtb(cls, path: str | Path, meter: AccessMeter | None = None,
                 label: str = "") -> "TreeAccess":
        with open(path, "rb") as handle:
            fdt = FdtBlobParse(handle).to_fdt()
        return cls(fdt, meter=meter, label=label or str(path))

    @property
    def root(self) -> FdtNode:
        return self.fdt.rootnode

    def resolve(self, path: str) -> FdtNode | None:
        """Resolve an absolute node path with metered sibling scans."""
        meter = self.meter
        meter.record("resolve", path=path, tree=self.label)
        meter.resolved_paths.append(path)
        if path == "/":
            meter.enter("/")
            return self.root
        current = self.root
        current_path = ""
        for part in [segment for segment in path.split("/") if segment]:
            current_path = "/" + part if current_path == "" else current_path + "/" + part
            match = None
            for index, subdata in enumerate(current.subdata):
                child_name = getattr(subdata, "name", None)
                meter.record(
                    "child_inspect",
                    at_path=current_path.rsplit("/", 1)[0] or "/",
                    index=index,
                    child_name=child_name,
                )
                if isinstance(subdata, FdtNode) and subdata.name == part:
                    match = subdata
                    break
            if match is None:
                return None
            current = match
            meter.enter(current_path)
        return current

    @staticmethod
    def path_of(node: FdtNode) -> str:
        parts: list[str] = []
        current: FdtNode | None = node
        while current is not None and current.name != "/":
            parts.append(current.name)
            current = current.get_parent_node()
        return "/" + "/".join(reversed(parts)) if parts else "/"

    def get_property(self, node: FdtNode, name: str) -> FdtProperty | None:
        path = self.path_of(node)
        self.meter.record("read_property", path=path, property=name, tree=self.label)
        for subdata in node.subdata:
            if isinstance(subdata, FdtProperty) and subdata.name == name:
                return subdata
        return None

    def words(self, node: FdtNode, name: str) -> list[int] | None:
        prop = self.get_property(node, name)
        if isinstance(prop, FdtPropertyWords):
            return list(prop.words)
        return None

    def set_words(self, node: FdtNode, name: str, words: list[int]) -> FdtPropertyWords:
        path = self.path_of(node)
        self.meter.record("write_property_words", path=path, property=name,
                          words=list(words), tree=self.label)
        new_prop = FdtPropertyWords(name, words)
        for index, subdata in enumerate(node.subdata):
            if isinstance(subdata, FdtProperty) and subdata.name == name:
                node.subdata[index] = new_prop
                return new_prop
        node.append(new_prop)
        return new_prop

    def phandle(self, node: FdtNode) -> int | None:
        words = self.words(node, "phandle")
        if words is not None and words:
            return words[0]
        words = self.words(node, "linux,phandle")
        if words is not None and words:
            return words[0]
        return None

    def provider_param_cells(self, node: FdtNode,
                             cells_property: str = "#clock-cells") -> int:
        words = self.words(node, cells_property)
        if words is not None and words:
            return int(words[0])
        return 0

    def iter_subtree(self, root_node: FdtNode) -> Iterator[tuple[str, FdtNode]]:
        """Yield ``(absolute path, node)`` for every node below ``root_node``."""
        root_path = self.path_of(root_node)
        stack: list[tuple[FdtNode, str]] = [(root_node, root_path)]
        while stack:
            node, path = stack.pop()
            self.meter.record("visit_node", path=path, tree=self.label)
            self.meter.enter(path)
            yield path, node
            children = [
                subdata for subdata in node.subdata if isinstance(subdata, FdtNode)
            ]
            for child in reversed(children):
                child_path = f"{path.rstrip('/')}/{child.name}" if path != "/" \
                    else f"/{child.name}"
                stack.append((child, child_path))

    def build_phandle_index(self) -> dict[int, str]:
        """Scan the whole tree once and map phandle values to node paths."""
        index: dict[int, str] = {}
        for path, node in self.iter_subtree(self.root):
            value = self.phandle(node)
            if value is not None:
                self.meter.record("phandle_index_entry", phandle=value, path=path)
                index.setdefault(value, path)
        return index

    def to_dtb_bytes(self) -> bytes:
        return self.fdt.to_dtb()


def clone_subtree(node: FdtNode) -> FdtNode:
    """Deep-copy a node subtree without copying parent back-references."""
    clone = FdtNode(node.name)
    for subdata in node.subdata:
        if isinstance(subdata, FdtNode):
            child = clone_subtree(subdata)
            child.set_parent_node(clone)
            clone.append(child)
        elif isinstance(subdata, FdtProperty):
            clone.append(deepcopy(subdata))
    return clone


def ensure_parent_nodes(root: FdtNode, target_path: str) -> FdtNode:
    """Create missing intermediate nodes for ``target_path`` and return parent."""
    parts = [part for part in target_path.split("/") if part]
    current = root
    for part in parts[:-1]:
        existing = None
        for subdata in current.subdata:
            if isinstance(subdata, FdtNode) and subdata.name == part:
                existing = subdata
                break
        if existing is None:
            existing = FdtNode(part)
            existing.set_parent_node(current)
            current.append(existing)
        current = existing
    return current


def attach_clone_at(target_fdt: Any, source_node: FdtNode, target_path: str,
                    meter: AccessMeter | None = None) -> FdtNode:
    parent = ensure_parent_nodes(target_fdt.rootnode, target_path)
    clone = clone_subtree(source_node)
    clone.set_parent_node(parent)
    parent.append(clone)
    if meter is not None:
        meter.record("migrate_node", target_path=target_path)
    return clone


def enumerate_clock_references(
    access: TreeAccess,
    branch_root_path: str,
    work_order_id: str,
    tree_id: str,
    source_dtb: str,
) -> list[ReferenceItem]:
    """Enumerate every clock reference entry under a branch root.

    The provider phandle is resolved through a whole-source phandle index;
    each entry is then walked with the provider's ``#clock-cells`` stride so
    parameter cells are preserved and counted.
    """
    meter = access.meter
    root_node = access.resolve(branch_root_path)
    if root_node is None:
        raise ValueError(f"branch root not found in {access.label}: {branch_root_path}")
    phandle_index = access.build_phandle_index()
    items: list[ReferenceItem] = []
    sequence = 0
    for consumer_path, consumer in access.iter_subtree(root_node):
        clocks_prop = access.get_property(consumer, "clocks")
        if not isinstance(clocks_prop, FdtPropertyWords):
            continue
        words = list(clocks_prop.words)
        offset = 0
        entry_index = 0
        while offset < len(words):
            phandle_word = words[offset]
            provider_path = phandle_index.get(phandle_word)
            item_id = f"{work_order_id}-{sequence:03d}"
            if provider_path is None:
                items.append(ReferenceItem(
                    item_id=item_id,
                    work_order_id=work_order_id,
                    tree_id=tree_id,
                    source_dtb=source_dtb,
                    consumer_source_path=consumer_path,
                    source_node_path=None,
                    property="clocks",
                    cell_position=offset,
                    entry_index=entry_index,
                    phandle_offset=0,
                    phandle=phandle_word,
                    provider_param_cells=None,
                    param_values=[],
                    resolved=False,
                ))
                sequence += 1
                break
            provider_node = access.resolve(provider_path)
            param_cells = access.provider_param_cells(provider_node)
            end = offset + 1 + param_cells
            if end > len(words):
                items.append(ReferenceItem(
                    item_id=item_id,
                    work_order_id=work_order_id,
                    tree_id=tree_id,
                    source_dtb=source_dtb,
                    consumer_source_path=consumer_path,
                    source_node_path=provider_path,
                    property="clocks",
                    cell_position=offset,
                    entry_index=entry_index,
                    phandle_offset=0,
                    phandle=phandle_word,
                    provider_param_cells=param_cells,
                    param_values=words[offset + 1:offset + 1 + param_cells],
                    resolved=False,
                ))
                sequence += 1
                break
            items.append(ReferenceItem(
                item_id=item_id,
                work_order_id=work_order_id,
                tree_id=tree_id,
                source_dtb=source_dtb,
                consumer_source_path=consumer_path,
                source_node_path=provider_path,
                property="clocks",
                cell_position=offset,
                entry_index=entry_index,
                phandle_offset=0,
                phandle=phandle_word,
                provider_param_cells=param_cells,
                param_values=words[offset + 1:end],
                resolved=True,
            ))
            sequence += 1
            offset = end
            entry_index += 1
    return items


def build_work_order_document(
    source_dtb: str | Path,
    work_order_id: str,
    tree_id: str,
    branch_root: str,
    source_dtb_label: str | None = None,
    meter: AccessMeter | None = None,
):
    """Scan a source DTB branch and return a :class:`WorkOrder`."""
    from .model import WorkOrder

    access = TreeAccess.from_dtb(source_dtb, meter=meter,
                                 label=source_dtb_label or str(source_dtb))
    items = enumerate_clock_references(
        access,
        branch_root_path=branch_root,
        work_order_id=work_order_id,
        tree_id=tree_id,
        source_dtb=source_dtb_label or str(source_dtb),
    )
    return WorkOrder(
        work_order_id=work_order_id,
        tree_id=tree_id,
        source_dtb=source_dtb_label or str(source_dtb),
        branch_root=branch_root,
        items=items,
        generated_at=now_iso(),
    )
