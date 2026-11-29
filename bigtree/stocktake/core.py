from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

try:
    import pandas as pd
except ImportError:  # pragma: no cover
    from unittest.mock import MagicMock

    pd = MagicMock()

__all__ = [
    "Change",
    "Conflict",
    "Node",
    "PathResult",
    "Result",
    "Stocktake",
    "dataframe_to_stocktake",
    "stocktake_to_dataframe",
]

STATUS_DETERMINED = "determined"
STATUS_PENDING = "pending"


@dataclass(frozen=True)
class Node:
    """A node in the warehouse registration.

    Attributes:
        node_id: Internal identifier, unique and stable across renames.
        name: Current display name, used for sibling uniqueness checks.
        parent: Explicit direct parent internal id, if any.
        candidates: Candidate parent internal ids supplied by an old order.
        quantity: Stock quantity held on the node.
    """

    node_id: str
    name: str
    parent: str | None = None
    candidates: tuple[str, ...] = ()
    quantity: int = 0


@dataclass(frozen=True)
class PathResult:
    """Resolved result for a single stock row.

    Attributes:
        node_id: Internal identifier of the original order or stock row.
        name: Current node name.
        quantity: Stock quantity.
        status: ``determined`` when every legal attachment gives the same full path,
            otherwise ``pending``.
        parent: Confirmed direct parent internal id, only when determined.
        path: Full path as internal ids from the total warehouse, only when determined.
        path_names: Full path as current node names, only when determined.
        candidates: Approved candidate parent internal ids from the original order.
        options: Full paths of every legal attachment, in internal ids.
        warehouse: Warehouse branch of the determined path, if any.
    """

    node_id: str
    name: str
    quantity: int
    status: str
    parent: str | None
    path: tuple[str, ...] | None
    path_names: tuple[str, ...] | None
    candidates: tuple[str, ...]
    options: tuple[tuple[str, ...], ...]
    warehouse: str | None = None

    @property
    def order_id(self) -> str:
        """Internal id of the original order."""
        return self.node_id

    @property
    def determined(self) -> bool:
        """Whether the row is booked into a warehouse."""
        return self.status == STATUS_DETERMINED

    @property
    def pending(self) -> bool:
        """Whether the row still has more than one legal full path."""
        return self.status == STATUS_PENDING


@dataclass(frozen=True)
class Change:
    """A stock row whose determination, pending state, or path changed."""

    node_id: str
    name: str
    quantity: int
    old_status: str | None
    new_status: str
    old_path: tuple[str, ...] | None
    new_path: tuple[str, ...] | None
    old_path_names: tuple[str, ...] | None = None
    new_path_names: tuple[str, ...] | None = None

    @property
    def order_id(self) -> str:
        """Internal id of the original order."""
        return self.node_id

    @property
    def kind(self) -> str:
        """Kind of change: ``determined``, ``pending``, or ``path_changed``."""
        if self.old_status == STATUS_PENDING and self.new_status == STATUS_DETERMINED:
            return STATUS_DETERMINED
        if self.old_status == STATUS_DETERMINED and self.new_status == STATUS_PENDING:
            return STATUS_PENDING
        return "path_changed"


@dataclass(frozen=True)
class Conflict:
    """A node that blocks a correction, with the reason it blocks."""

    node_id: str
    name: str
    parent: str | None
    candidates: tuple[str, ...]
    reason: str


@dataclass
class Result:
    """Outcome of a reconciliation.

    Attributes:
        ok: Whether the registration has a legal global attachment.
        paths: Result by node internal id.
        changes: Stock rows determined, moved to pending, or re-pathed.
        conflicts: Blocking nodes when ``ok`` is False.
    """

    ok: bool
    paths: dict[str, PathResult] = field(default_factory=dict)
    changes: list[Change] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)

    def subtotal(self, warehouse: str) -> int:
        """Return the quantity booked under a warehouse."""
        return sum(
            result.quantity
            for result in self.paths.values()
            if result.warehouse == warehouse
        )

    def subtotals(self) -> dict[str, int]:
        """Return quantities booked under every warehouse branch."""
        subtotals: dict[str, int] = {}
        for result in self.paths.values():
            if result.warehouse is not None:
                subtotals[result.warehouse] = (
                    subtotals.get(result.warehouse, 0) + result.quantity
                )
        return subtotals

    def pending(self) -> int:
        """Return the quantity that could not be booked."""
        return sum(
            result.quantity
            for result in self.paths.values()
            if result.status == STATUS_PENDING
        )

    def rows(self) -> list[PathResult]:
        """Return all rows in registration order."""
        return list(self.paths.values())

    def stock_rows(self) -> list[PathResult]:
        """Return rows carrying stock, in registration order."""
        return [result for result in self.paths.values() if result.quantity]

    def __getitem__(self, node_id: str) -> PathResult:
        return self.paths[node_id]

    def __iter__(self):
        return iter(self.paths.values())


class Stocktake:
    """Warehouse stocktake built from a parent-child registration.

    Every node has at most one parent and must connect back to the total
    warehouse. Sibling names must be unique, and the registration must be
    acyclic. New orders carry an explicit parent internal id; old orders carry
    the candidate parent internal ids approved when the order was received.

    A stock row is booked into a warehouse only when every legal global
    attachment gives it the same full path. Otherwise it stays pending, even
    when every legal attachment would end in the same warehouse.

    Examples:
        >>> import pandas as pd
        >>> from bigtree.stocktake import dataframe_to_stocktake
        >>> data = pd.DataFrame([
        ...     ["总仓", "总仓", 0, None, []],
        ...     ["北仓", "北仓", 0, "总仓", []],
        ...     ["南仓", "南仓", 0, "总仓", []],
        ...     ["R1", "R1", 0, "北仓", []],
        ...     ["R2", "R2", 0, "南仓", []],
        ...     ["C", "空位", 0, "R1", []],
        ...     ["A1", "备件箱", 1, None, ["R1", "R2"]],
        ...     ["D1", "盘点车-1", 7, None, ["A1", "R2"]],
        ... ], columns=["id", "name", "quantity", "parent", "candidates"])
        >>> stocktake = dataframe_to_stocktake(data)
        >>> stocktake.subtotal("北仓"), stocktake.subtotal("南仓"), stocktake.pending()
        (0, 0, 8)
    """

    def __init__(self, root: str = "总仓") -> None:
        """Initialize an empty registration.

        Args:
            root: Internal id of the total warehouse.
        """
        self.root = str(root)
        self._nodes: dict[str, Node] = {
            self.root: Node(self.root, self.root, parent=None)
        }
        self._locked: dict[str, str] = {}
        self._last_result: Result | None = None

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------
    @classmethod
    def from_dataframe(
        cls,
        data: pd.DataFrame,
        node_id_col: str | None = None,
        name_col: str | None = None,
        quantity_col: str | None = None,
        parent_col: str | None = None,
        candidates_col: str | None = None,
        root: str | None = None,
        candidate_sep: str | None = None,
    ) -> "Stocktake":
        """Build a stocktake from a pandas DataFrame.

        The DataFrame can mix new orders and old orders:

        - New orders fill `parent_col` with an explicit parent internal id.
        - Old orders fill `candidates_col` with approved candidate parent internal ids.
        - Rows without stock can be included to register racks, bins, and warehouses.

        Column names are inferred when not given, accepting common English and
        Chinese aliases. Candidates may be a list/tuple/set, or a string separated
        by comma, semicolon, pipe, Chinese comma/enumeration comma, or whitespace.

        Repeated rows with the same internal id are merged: candidate parent ids
        are combined, and name, quantity, and explicit parent must agree.

        Args:
            data: registration rows.
            node_id_col: column containing internal ids, inferred when omitted.
            name_col: column containing current names, defaults to internal id.
            quantity_col: column containing stock quantities, defaults to 0.
            parent_col: column containing explicit parent internal ids.
            candidates_col: column containing candidate parent internal ids.
            root: internal id of the total warehouse, inferred when omitted.
            candidate_sep: optional separator for candidate strings.

        Returns:
            Stocktake
        """
        if not len(data.columns):
            raise ValueError("Data does not contain any columns, check `data`")
        if not len(data):
            raise ValueError("Data does not contain any rows, check `data`")

        node_id_col = node_id_col or _find_column(
            data,
            (
                "node_id",
                "id",
                "internal_id",
                "order_id",
                "内部号",
                "原单",
                "原单号",
            ),
        )
        if node_id_col is None:
            raise ValueError("Node id column not found, check `node_id_col`")
        name_col = name_col or _find_column(
            data, ("name", "node_name", "名称", "节点名称", "品名")
        )
        quantity_col = quantity_col or _find_column(
            data, ("quantity", "qty", "stock", "库存", "数量", "件数")
        )
        parent_col = parent_col or _find_column(
            data,
            (
                "parent",
                "parent_id",
                "parent_node_id",
                "parent_internal_id",
                "父级",
                "父级内部号",
                "父级编号",
            ),
        )
        candidates_col = candidates_col or _find_column(
            data,
            (
                "candidates",
                "candidate",
                "candidate_parents",
                "candidate_parent_ids",
                "candidate_internal_ids",
                "候选",
                "父级候选",
                "候选内部号",
                "父级候选内部号",
                "候选父级",
            ),
        )
        if not parent_col and not candidates_col:
            raise ValueError(
                "Parent or candidate column not found, check `parent_col` and `candidates_col`"
            )

        records = data.to_dict(orient="records")
        root = (
            str(root)
            if root is not None
            else _infer_root_id(records, node_id_col, parent_col, candidates_col)
        )
        stocktake = cls(root)

        merged: dict[str, dict[str, Any]] = {}
        for row in records:
            node_id = _as_text(row.get(node_id_col))
            if node_id is None:
                raise ValueError(
                    f"Node id cannot be empty, check column: {node_id_col}"
                )
            name = _as_text(row.get(name_col)) if name_col else None
            name = name if name is not None else node_id
            quantity = _as_quantity(row.get(quantity_col)) if quantity_col else 0
            parent = _as_text(row.get(parent_col)) if parent_col else None
            candidates = (
                _as_candidates(row.get(candidates_col), candidate_sep)
                if candidates_col
                else ()
            )
            if node_id in merged:
                entry = merged[node_id]
                if entry["name"] not in (None, name):
                    raise ValueError(
                        f"Conflicting names for node {node_id!r}: "
                        f"{entry['name']!r} and {name!r}"
                    )
                if entry["quantity"] not in (None, quantity):
                    raise ValueError(
                        f"Conflicting quantities for node {node_id!r}: "
                        f"{entry['quantity']} and {quantity}"
                    )
                if entry["parent"] not in (None, parent):
                    raise ValueError(
                        f"Multiple explicit parents for node {node_id!r}: "
                        f"{entry['parent']!r} and {parent!r}"
                    )
                entry["name"] = entry["name"] or name
                entry["quantity"] = (
                    quantity if entry["quantity"] is None else entry["quantity"]
                )
                entry["parent"] = entry["parent"] or parent
                entry["candidates"] = tuple(
                    dict.fromkeys(entry["candidates"] + candidates)
                )
            else:
                merged[node_id] = {
                    "name": name,
                    "quantity": quantity,
                    "parent": parent,
                    "candidates": candidates,
                }

        for node_id, entry in merged.items():
            if node_id == stocktake.root:
                if entry["parent"] is not None:
                    raise ValueError(
                        f"Root node {stocktake.root!r} cannot have a parent"
                    )
                stocktake._nodes[node_id] = Node(
                    node_id,
                    entry["name"],
                    None,
                    entry["candidates"],
                    entry["quantity"],
                )
            else:
                stocktake.add(
                    node_id,
                    entry["name"],
                    entry["quantity"],
                    entry["parent"],
                    entry["candidates"],
                )

        stocktake._validate_global()
        stocktake._last_result = stocktake._evaluate()
        return stocktake

    def add(
        self,
        node_id: str,
        name: str,
        quantity: int = 0,
        parent: str | None = None,
        candidates: Iterable[str] = (),
    ) -> Node:
        """Register or update a node.

        Args:
            node_id: internal id, stable across renames.
            name: current display name.
            quantity: stock quantity.
            parent: explicit parent internal id for a new order.
            candidates: candidate parent internal ids for an old order.

        Returns:
            Registered node.
        """
        node_id = str(node_id)
        candidates = tuple(dict.fromkeys(str(item) for item in candidates))
        node = Node(
            node_id,
            str(name),
            str(parent) if parent is not None else None,
            candidates,
            int(quantity),
        )
        self._nodes[node_id] = node
        self._last_result = None
        return node

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    def evaluate(self) -> Result:
        """Recompute the whole registration."""
        result = self._evaluate()
        self._last_result = result
        return result

    def row(self, node_id: str) -> PathResult:
        """Return the result for a single internal id."""
        return self._current().paths[str(node_id)]

    @property
    def last_result(self) -> Result | None:
        """Result of the latest import, correction, or evaluation."""
        return self._last_result

    @property
    def changes(self) -> list[Change]:
        """Stock rows determined, moved to pending, or re-pathed by the latest change."""
        result = self._current()
        return list(result.changes)

    def subtotal(self, warehouse: str) -> int:
        """Return the quantity booked under a warehouse."""
        return self._current().subtotal(warehouse)

    def subtotals(self) -> dict[str, int]:
        """Return quantities booked under every warehouse branch."""
        return self._current().subtotals()

    def pending(self) -> int:
        """Return the quantity that could not be booked."""
        return self._current().pending()

    def to_dataframe(self, include_zero: bool = True) -> pd.DataFrame:
        """Export stocktake rows.

        Each row is keyed by internal id and carries the original order id,
        candidates, confirmed direct parent, and determined full path.

        Args:
            include_zero: include rows with zero quantity (racks, bins, warehouses).

        Returns:
            pandas DataFrame
        """
        result = self._current()
        rows = []
        for path_result in result.paths.values():
            if not include_zero and not path_result.quantity:
                continue
            rows.append(
                {
                    "node_id": path_result.node_id,
                    "order_id": path_result.node_id,
                    "name": path_result.name,
                    "quantity": path_result.quantity,
                    "status": path_result.status,
                    "candidates": list(path_result.candidates),
                    "options": list(path_result.options),
                    "parent": path_result.parent,
                    "path": _join(path_result.path),
                    "path_ids": list(path_result.path)
                    if path_result.path is not None
                    else None,
                    "path_names": _join(path_result.path_names),
                    "warehouse": path_result.warehouse,
                }
            )
        return pd.DataFrame(
            rows,
            columns=[
                "node_id",
                "order_id",
                "name",
                "quantity",
                "status",
                "candidates",
                "options",
                "parent",
                "path",
                "path_ids",
                "path_names",
                "warehouse",
            ],
        )

    def to_tree(self) -> Any:
        """Build a BigTree ``Node`` containing all determined rows.

        Pending rows are omitted because they have no determined parent.

        Returns:
            Root ``Node`` of the determined warehouse tree.
        """
        from bigtree.node import node

        result = self._current()
        root_node = node.Node(
            result.paths[self.root].name, quantity=result.paths[self.root].quantity
        )
        created: dict[str, Any] = {self.root: root_node}
        for path_result in result.paths.values():
            if path_result.node_id == self.root or path_result.path is None:
                continue
            parent_node = created[path_result.parent]
            created[path_result.node_id] = node.Node(
                path_result.name,
                parent=parent_node,
                quantity=path_result.quantity,
            )
        return root_node

    def show(self, **kwargs: Any) -> None:
        """Print the determined warehouse tree."""
        self.to_tree().show(**kwargs)

    # ------------------------------------------------------------------
    # Corrections
    # ------------------------------------------------------------------
    def rename(self, node_id: str, name: str) -> Result:
        """Rename a node.

        The change is rejected, leaving subtotals and pending quantities
        unchanged, when it makes the registration have no legal attachment.

        Args:
            node_id: internal id of the node.
            name: new current name.

        Returns:
            Result
        """
        node_id = str(node_id)
        if node_id not in self._nodes:
            raise KeyError(f"Node {node_id!r} not found")
        previous = self._current()
        node = self._nodes[node_id]
        self._nodes[node_id] = Node(
            node.node_id, str(name), node.parent, node.candidates, node.quantity
        )
        result = self._evaluate(changes_from=previous.paths)
        if result.ok:
            self._last_result = result
            return result
        conflicts = self._explain(node_id, f"renamed to {name!r}")
        self._nodes[node_id] = node
        rejected = Result(
            ok=False,
            paths=previous.paths,
            changes=[],
            conflicts=conflicts,
        )
        self._last_result = rejected
        return rejected

    def lock_parent(self, node_id: str, parent_id: str) -> Result:
        """Lock an old order to an explicit direct parent.

        Args:
            node_id: internal id of the order.
            parent_id: internal id of the parent to lock to.

        Returns:
            Result
        """
        node_id = str(node_id)
        parent_id = str(parent_id)
        if node_id not in self._nodes:
            raise KeyError(f"Node {node_id!r} not found")
        if node_id == self.root:
            raise ValueError("Root node cannot be locked to a parent")
        previous = self._current()
        previous_lock = self._locked.get(node_id)
        self._locked[node_id] = parent_id
        result = self._evaluate(changes_from=previous.paths)
        if result.ok:
            self._last_result = result
            return result
        conflicts = self._explain(node_id, f"locked to {parent_id!r}")
        if previous_lock is None:
            self._locked.pop(node_id, None)
        else:
            self._locked[node_id] = previous_lock
        rejected = Result(
            ok=False,
            paths=previous.paths,
            changes=[],
            conflicts=conflicts,
        )
        self._last_result = rejected
        return rejected

    def unlock_parent(self, node_id: str) -> Result:
        """Remove the lock on an old order, restoring its approved candidates.

        Args:
            node_id: internal id of the order.

        Returns:
            Result
        """
        node_id = str(node_id)
        if node_id not in self._nodes:
            raise KeyError(f"Node {node_id!r} not found")
        previous = self._current()
        previous_lock = self._locked.pop(node_id, None)
        result = self._evaluate(changes_from=previous.paths)
        if result.ok:
            self._last_result = result
            return result
        conflicts = self._explain(node_id, "unlocked")
        if previous_lock is not None:
            self._locked[node_id] = previous_lock
        rejected = Result(
            ok=False,
            paths=previous.paths,
            changes=[],
            conflicts=conflicts,
        )
        self._last_result = rejected
        return rejected

    # Aliases
    set_name = rename
    confirm_parent = lock_parent
    unlock = unlock_parent

    def _current(self) -> Result:
        if self._last_result is None or not self._last_result.ok:
            self._last_result = self._evaluate()
        return self._last_result

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------
    def _options(self, node_id: str) -> tuple[str, ...]:
        if node_id in self._locked:
            return (self._locked[node_id],)
        node = self._nodes[node_id]
        if node.parent is not None:
            return (node.parent,)
        return tuple(dict.fromkeys(node.candidates))

    def _validate_global(self) -> None:
        if self._solve() is None:
            conflicts = self._explain(None, "import")
            details = "; ".join(
                f"{item.node_id}: {item.reason}" for item in conflicts[:10]
            )
            raise ValueError(
                "No legal attachment for the registration, check parent candidates"
                + (f"\n{details}" if details else "")
            )

    def _evaluate(
        self,
        changes_from: Mapping[str, PathResult] | None = None,
    ) -> Result:
        chosen = self._solve()
        if chosen is None:
            return Result(ok=False, conflicts=self._explain(None, "evaluation"))
        paths = self._resolve_paths()
        result = Result(ok=True)
        for node_id, node in self._nodes.items():
            path = paths.get(node_id)
            path_names = None
            if path is not None:
                path_names = tuple(self._nodes[item].name for item in path)
            options = tuple(
                tuple(reversed(chain)) for chain in self._option_chains(node_id)
            )
            result.paths[node_id] = PathResult(
                node_id=node_id,
                name=node.name,
                quantity=node.quantity,
                status=STATUS_DETERMINED if path is not None else STATUS_PENDING,
                parent=path[-2] if path is not None and len(path) > 1 else None,
                path=path,
                path_names=path_names,
                candidates=node.candidates,
                options=options,
                warehouse=path[1] if path is not None and len(path) > 2 else None,
            )
        if changes_from is not None:
            result.changes = self._diff(changes_from, result)
        return result

    def _solve(
        self,
        fixed: Mapping[str, str] | None = None,
    ) -> dict[str, str] | None:
        """Find one legal global assignment, optionally with fixed parents."""
        domains: dict[str, list[str]] = {}
        fixed = fixed or {}
        for node_id in self._nodes:
            if node_id == self.root:
                continue
            if node_id in fixed:
                parent = fixed[node_id]
                if parent not in self._nodes or parent == node_id:
                    return None
                domains[node_id] = [parent]
            else:
                parents = [
                    parent
                    for parent in self._options(node_id)
                    if parent in self._nodes and parent != node_id
                ]
                if not parents:
                    return None
                domains[node_id] = list(dict.fromkeys(parents))
        return self._search(domains, {}, {})

    def _search(
        self,
        domains: dict[str, list[str]],
        chosen: dict[str, str],
        used: dict[tuple[str, str], str],
    ) -> dict[str, str] | None:
        domains = {key: list(value) for key, value in domains.items()}
        chosen = dict(chosen)
        used = dict(used)

        # Propagate singleton domains and sibling-name collisions.
        changed = True
        while changed:
            changed = False
            for node_id in list(domains):
                domain = domains[node_id]
                if len(domain) == 1:
                    parent = domain[0]
                    key = (parent, self._nodes[node_id].name)
                    if key in used and used[key] != node_id:
                        return None
                    used[key] = node_id
                    chosen[node_id] = parent
                    del domains[node_id]
                    changed = True
            if not changed:
                continue
            for node_id, domain in list(domains.items()):
                narrowed = [
                    parent
                    for parent in domain
                    if (parent, self._nodes[node_id].name) not in used
                ]
                if not narrowed:
                    return None
                if len(narrowed) != len(domain):
                    domains[node_id] = narrowed
                    changed = True

        if not domains:
            return chosen if self._reaches_root(chosen) else None

        node_id = min(domains, key=lambda item: len(domains[item]))
        for parent in domains[node_id]:
            if (parent, self._nodes[node_id].name) in used:
                continue
            if self._would_cycle(chosen, node_id, parent):
                continue
            next_domains = {key: list(value) for key, value in domains.items()}
            del next_domains[node_id]
            next_chosen = dict(chosen)
            next_chosen[node_id] = parent
            next_used = dict(used)
            next_used[(parent, self._nodes[node_id].name)] = node_id
            result = self._search(next_domains, next_chosen, next_used)
            if result is not None:
                return result
        return None

    def _reaches_root(self, chosen: Mapping[str, str]) -> bool:
        for node_id in self._nodes:
            if node_id == self.root:
                continue
            seen = set()
            current: str | None = node_id
            while current != self.root:
                if current is None or current in seen or current not in chosen:
                    return False
                seen.add(current)
                current = chosen[current]
        return True

    def _resolve_paths(self) -> dict[str, tuple[str, ...]]:
        """Resolve the unique full path of every determined node."""
        determined: dict[str, tuple[str, ...]] = {self.root: (self.root,)}
        for node_id in self._nodes:
            if node_id == self.root:
                continue
            possible = self._possible_paths(node_id)
            if len(possible) == 1:
                determined[node_id] = possible[0]
        return determined

    def _possible_paths(self, node_id: str) -> list[tuple[str, ...]]:
        """Return full paths that occur in at least one legal global assignment."""
        possible: dict[tuple[str, ...], None] = {}
        for chain in self._option_chains(node_id):
            fixed = {chain[index]: chain[index + 1] for index in range(len(chain) - 1)}
            if self._solve(fixed) is not None:
                possible[tuple(reversed(chain))] = None
        return list(possible)

    def _option_chains(self, node_id: str) -> list[tuple[str, ...]]:
        """Enumerate candidate chains from a node up to the total warehouse."""
        chains: list[tuple[str, ...]] = []
        seen: set[tuple[str, ...]] = set()
        stack: list[tuple[str, tuple[str, ...]]] = [(node_id, (node_id,))]
        while stack:
            current, chain = stack.pop()
            if current == self.root:
                if chain not in seen:
                    seen.add(chain)
                    chains.append(chain)
                continue
            for parent in self._options(current):
                if parent in chain or parent not in self._nodes:
                    continue
                stack.append((parent, chain + (parent,)))
        return chains

    @staticmethod
    def _would_cycle(chosen: Mapping[str, str], node_id: str, parent: str) -> bool:
        current: str | None = parent
        seen = set()
        while current is not None:
            if current == node_id or current in seen:
                return True
            seen.add(current)
            current = chosen.get(current)
        return False

    @staticmethod
    def _diff(previous: Mapping[str, PathResult], current: Result) -> list[Change]:
        changes: list[Change] = []
        for node_id, result in current.paths.items():
            if not result.quantity:
                continue
            old = previous.get(node_id)
            if (
                old is None
                or old.status != result.status
                or old.path != result.path
                or old.path_names != result.path_names
            ):
                changes.append(
                    Change(
                        node_id=node_id,
                        name=result.name,
                        quantity=result.quantity,
                        old_status=old.status if old else None,
                        new_status=result.status,
                        old_path=old.path if old else None,
                        new_path=result.path,
                        old_path_names=old.path_names if old else None,
                        new_path_names=result.path_names,
                    )
                )
        return changes

    # ------------------------------------------------------------------
    # Conflict explanation
    # ------------------------------------------------------------------
    def _explain(self, corrected_node: str | None, correction: str) -> list[Conflict]:
        """Report the minimal set of rows that block the attempted registration."""
        core = self._dependency_core()
        if core is None:
            core = self._deletion_core(corrected_node)
        if corrected_node is not None:
            core.add(corrected_node)

        order = {node_id: index for index, node_id in enumerate(self._nodes)}
        conflicts = []
        for node_id in sorted(core, key=lambda item: order.get(item, 0)):
            node = self._nodes[node_id]
            conflicts.append(
                Conflict(
                    node_id=node_id,
                    name=node.name,
                    parent=(
                        self._locked.get(node_id, node.parent)
                        if node_id != self.root
                        else None
                    ),
                    candidates=node.candidates,
                    reason=self._conflict_reason(node_id, corrected_node, correction),
                )
            )
        return conflicts

    def _dependency_core(self) -> set[str] | None:
        """Find blocking rows by propagating forced parents and their causes."""
        domains: dict[str, list[str]] = {}
        causes: dict[str, set[str]] = {}
        for node_id in self._nodes:
            if node_id == self.root:
                continue
            parents = [
                parent
                for parent in self._options(node_id)
                if parent in self._nodes and parent != node_id
            ]
            domains[node_id] = list(dict.fromkeys(parents))
            causes[node_id] = {node_id}

        used: dict[tuple[str, str], str] = {}
        occupied_causes: dict[tuple[str, str], set[str]] = {}
        changed = True
        while changed:
            changed = False
            for node_id in list(domains):
                domain = domains[node_id]
                if len(domain) == 1:
                    parent = domain[0]
                    key = (parent, self._nodes[node_id].name)
                    if key in used and used[key] != node_id:
                        return set(causes[node_id]) | set(occupied_causes[key])
                    used[key] = node_id
                    occupied_causes[key] = set(causes[node_id])
                    del domains[node_id]
                    changed = True
            if not changed:
                continue
            for node_id, domain in list(domains.items()):
                remaining = []
                for parent in domain:
                    key = (parent, self._nodes[node_id].name)
                    if key in used:
                        causes[node_id] |= occupied_causes[key]
                        causes[node_id].add(node_id)
                    else:
                        remaining.append(parent)
                if not remaining:
                    core = set(causes[node_id])
                    for parent in domain:
                        key = (parent, self._nodes[node_id].name)
                        if key in used:
                            core |= occupied_causes[key]
                    return core
                if len(remaining) != len(domain):
                    domains[node_id] = remaining
                    changed = True
        return None

    def _deletion_core(self, corrected_node: str | None) -> set[str]:
        """Fallback: shrink the blocking set by trying removals."""
        candidates = [
            node_id
            for node_id, node in self._nodes.items()
            if node_id != self.root
            and node.quantity
            and not any(
                other.parent == node_id
                for other in self._nodes.values()
                if other.node_id != node_id
            )
        ]
        if not candidates:
            return {corrected_node} if corrected_node else set()
        core = set(candidates)
        for node_id in list(candidates):
            trial = core - {node_id}
            if not self._solve_without(trial):
                core = trial
        return core

    def _solve_without(self, enabled: set[str]) -> bool:
        """Check whether a subset of stock rows can be legally attached."""
        fixed: dict[str, str] = {}
        for node_id in enabled:
            options = [
                parent
                for parent in self._options(node_id)
                if parent == self.root
                or parent in self._nodes
                and (self._nodes[parent].quantity == 0 or parent in enabled)
            ]
            if not options:
                return False
            fixed[node_id] = options[0]
        result = self._solve(fixed)
        return result is not None

    def _conflict_reason(
        self,
        node_id: str,
        corrected_node: str | None,
        correction: str,
    ) -> str:
        node = self._nodes[node_id]
        if node_id == corrected_node:
            prefix = f"correction {correction}"
        elif node_id in self._locked:
            prefix = f"locked to {self._locked[node_id]!r}"
        elif node.parent is not None:
            prefix = f"explicit parent {node.parent!r}"
        elif node.candidates:
            prefix = "old order candidates " + ", ".join(node.candidates)
        else:
            prefix = "no parent"
        return f"{prefix}; sibling names cannot be kept unique"


# ----------------------------------------------------------------------
# Convenience functions
# ----------------------------------------------------------------------
def dataframe_to_stocktake(
    data: pd.DataFrame,
    node_id_col: str | None = None,
    name_col: str | None = None,
    quantity_col: str | None = None,
    parent_col: str | None = None,
    candidates_col: str | None = None,
    root: str | None = None,
    candidate_sep: str | None = None,
) -> Stocktake:
    """Build a :class:`Stocktake` from a pandas DataFrame.

    Args:
        data: registration rows.
        node_id_col: column containing internal ids.
        name_col: column containing current names.
        quantity_col: column containing stock quantities.
        parent_col: column containing explicit parent internal ids for new orders.
        candidates_col: column containing candidate parent internal ids for old orders.
        root: internal id of the total warehouse.
        candidate_sep: optional separator for candidate strings.

    Returns:
        Stocktake
    """
    return Stocktake.from_dataframe(
        data,
        node_id_col=node_id_col,
        name_col=name_col,
        quantity_col=quantity_col,
        parent_col=parent_col,
        candidates_col=candidates_col,
        root=root,
        candidate_sep=candidate_sep,
    )


def stocktake_to_dataframe(
    stocktake: Stocktake, include_zero: bool = True
) -> pd.DataFrame:
    """Export a :class:`Stocktake` to a pandas DataFrame.

    Args:
        stocktake: stocktake to export.
        include_zero: include rows with zero quantity.

    Returns:
        pandas DataFrame
    """
    return stocktake.to_dataframe(include_zero=include_zero)


# ----------------------------------------------------------------------
# DataFrame helpers
# ----------------------------------------------------------------------
def _find_column(data: pd.DataFrame, aliases: Sequence[str]) -> str | None:
    for alias in aliases:
        if alias in data.columns:
            return alias
    return None


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    text = str(value).strip()
    return text if text else None


def _as_quantity(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, float) and math.isnan(value):
        return 0
    if isinstance(value, str) and not value.strip():
        return 0
    return int(value)


def _as_candidates(value: Any, sep: str | None = None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, float) and math.isnan(value):
        return ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item).strip() for item in value if _as_text(item) is not None)
    if hasattr(value, "tolist"):
        return _as_candidates(value.tolist(), sep)
    text = str(value).strip()
    if not text:
        return ()
    if sep is not None:
        parts = text.split(sep)
    else:
        for delimiter in (",", ";", "|", "，", "、"):
            text = text.replace(delimiter, " ")
        parts = text.split()
    return tuple(item.strip() for item in parts if item.strip())


def _infer_root_id(
    rows: Sequence[Mapping[str, Any]],
    node_id_col: str,
    parent_col: str | None,
    candidates_col: str | None,
) -> str:
    ids = {
        _as_text(row.get(node_id_col))
        for row in rows
        if _as_text(row.get(node_id_col)) is not None
    }
    referenced: set[str] = set()
    for row in rows:
        if parent_col:
            parent = _as_text(row.get(parent_col))
            if parent is not None:
                referenced.add(parent)
        if candidates_col:
            referenced.update(_as_candidates(row.get(candidates_col)))

    roots = []
    for row in rows:
        node_id = _as_text(row.get(node_id_col))
        if node_id is None:
            continue
        parent = _as_text(row.get(parent_col)) if parent_col else None
        candidates = _as_candidates(row.get(candidates_col)) if candidates_col else ()
        if not parent and not candidates:
            roots.append(node_id)
    if len(roots) == 1:
        return roots[0]
    missing = referenced - ids
    if len(missing) == 1:
        return next(iter(missing))
    if len(roots) > 1:
        raise ValueError(
            "Unable to determine root node, check `root`; "
            f"possible roots: {sorted(dict.fromkeys(roots))}"
        )
    raise ValueError(
        "Unable to determine root node, check `root`; rows must connect to one root"
    )


def _join(path: Iterable[str] | None) -> str | None:
    if path is None:
        return None
    return "/".join(path)
