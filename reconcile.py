#!/usr/bin/env python3
"""Reconciliation planner for outbound orders against ORC cold-archive receipts.

The archive group provides, for every stripe, its read cost, the available
column statistics and a few manually verified rows.  Unread rows are only
constrained by the per-column statistics -- the joint combination of column
values inside a row is invisible until the stripe is actually read, and a
whole candidate block returned by a predicate is never treated as matched
row by row.

Given an audit request (JSON) this tool emits a plan (JSON):

* the confirmed reconciliation pairs: pairs that appear in *every* maximum
  matching of *every* world still consistent with the observations (one
  receipt clears at most one order, so feasibility is decided by maximum
  bipartite matching, never by pairwise compatibility alone);
* the next stripe to read, chosen so that the worst-case total cost until
  all confirmable pairs are determined is minimal (ties broken by file
  name, then stripe number);
* when the budget cannot cover that worst-case cost, the orders that are
  still ambiguous plus two witness reconciliations that both agree with
  the verified rows and the remaining ORC statistics.

Usage:  python3 reconcile.py [request.json]   (stdin when omitted)
"""

from __future__ import annotations

import json
import sys
from functools import lru_cache
from itertools import product

MAX_FILLINGS_PER_STRIPE = 100_000
MAX_WORLDS_PER_STATE = 200_000


class InputError(ValueError):
    """Raised when the audit request is inconsistent."""


# ---------------------------------------------------------------------------
# Maximum matching primitives (slots on the left, orders on the right).
# A world is fully described by its signature: one order-bitmask per slot.
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _max_match_size(masks: tuple[int, ...], n_orders: int) -> int:
    match = [-1] * n_orders

    def augment(slot: int, seen: list[bool]) -> bool:
        bits = masks[slot]
        for order in range(n_orders):
            if (bits >> order) & 1 and not seen[order]:
                seen[order] = True
                if match[order] < 0 or augment(match[order], seen):
                    match[order] = slot
                    return True
        return False

    size = 0
    for slot in range(len(masks)):
        if masks[slot] and augment(slot, [False] * n_orders):
            size += 1
    return size


@lru_cache(maxsize=None)
def _essential_edges(masks: tuple[int, ...], n_orders: int) -> tuple[tuple[int, int], ...]:
    """Edges (order, slot) contained in *every* maximum matching."""
    nu = _max_match_size(masks, n_orders)
    essential = []
    for slot, bits in enumerate(masks):
        for order in range(n_orders):
            if (bits >> order) & 1:
                reduced = list(masks)
                reduced[slot] = bits & ~(1 << order)
                if _max_match_size(tuple(reduced), n_orders) < nu:
                    essential.append((order, slot))
    return tuple(essential)


@lru_cache(maxsize=None)
def _matchable_orders(masks: tuple[int, ...], n_orders: int) -> tuple[int, ...]:
    """Orders that are matched in at least one maximum matching."""
    nu = _max_match_size(masks, n_orders)
    result = []
    for order in range(n_orders):
        reduced = tuple(bits & ~(1 << order) for bits in masks)
        if _max_match_size(reduced, n_orders) == nu - 1:
            result.append(order)
    return tuple(result)


@lru_cache(maxsize=None)
def _one_matching(masks: tuple[int, ...], n_orders: int) -> tuple[tuple[int, int], ...]:
    match = [-1] * n_orders

    def augment(slot: int, seen: list[bool]) -> bool:
        bits = masks[slot]
        for order in range(n_orders):
            if (bits >> order) & 1 and not seen[order]:
                seen[order] = True
                if match[order] < 0 or augment(match[order], seen):
                    match[order] = slot
                    return True
        return False

    for slot in range(len(masks)):
        if masks[slot]:
            augment(slot, [False] * n_orders)
    return tuple((order, match[order]) for order in range(n_orders) if match[order] >= 0)


# ---------------------------------------------------------------------------
# Input model.
# ---------------------------------------------------------------------------


class Column:
    def __init__(self, name: str, spec: dict):
        self.name = name
        if "values" not in spec or not spec["values"]:
            raise InputError(f"column {name!r} needs a non-empty 'values' list")
        self.values = list(spec["values"])
        if any(v is None for v in self.values):
            raise InputError(f"column {name!r}: null is not a valid value")
        if len(set(map(repr, self.values))) != len(self.values):
            raise InputError(f"column {name!r}: duplicate values")
        self.nullable = bool(spec.get("nullable", False))
        self.index = {repr(v): i for i, v in enumerate(self.values)}

    def position(self, value) -> int:
        key = repr(value)
        if key not in self.index:
            raise InputError(f"value {value!r} not in domain of column {self.name!r}")
        return self.index[key]


class Order:
    def __init__(self, spec: dict, columns: dict[str, Column]):
        try:
            self.id = spec["id"]
            self.site = spec["site"]
            self.amount = spec["amount"]
            time_min = spec["time_min"]
            time_max = spec["time_max"]
        except KeyError as exc:
            raise InputError(f"order missing field {exc}") from exc
        columns["site"].position(self.site)
        columns["amount"].position(self.amount)
        self.time_min_i = columns["time"].position(time_min)
        self.time_max_i = columns["time"].position(time_max)
        if self.time_min_i > self.time_max_i:
            raise InputError(f"order {self.id!r}: time_min after time_max")


class Stripe:
    def __init__(self, spec: dict):
        try:
            self.file = spec["file"]
            self.stripe = spec["stripe"]
            self.cost = spec["cost"]
            self.rows = spec["rows"]
        except KeyError as exc:
            raise InputError(f"stripe missing field {exc}") from exc
        if self.cost < 0 or self.rows < 0:
            raise InputError("stripe cost/rows must be non-negative")
        self.stats = dict(spec.get("stats", {}))
        self.known = {}  # row index -> {column: value}
        for entry in spec.get("known_rows", []):
            row = entry["row"]
            if not 0 <= row < self.rows:
                raise InputError(f"known row {row} out of range in {self.file}#{self.stripe}")
            self.known[row] = {k: v for k, v in entry.items() if k != "row"}
        self.read = bool(spec.get("read", False))

    @property
    def key(self):
        return (self.file, self.stripe)


# ---------------------------------------------------------------------------
# The planner.
# ---------------------------------------------------------------------------


class Planner:
    def __init__(self, spec: dict):
        col_specs = spec.get("columns")
        if not isinstance(col_specs, dict):
            raise InputError("'columns' must be an object of name -> spec")
        for required in ("site", "amount", "time"):
            if required not in col_specs:
                raise InputError(f"missing required column {required!r}")
        self.column_names = list(col_specs)
        self.columns = [Column(name, col_specs[name]) for name in self.column_names]
        self.col_by_name = dict(zip(self.column_names, self.columns))
        self.i_site = self.column_names.index("site")
        self.i_amount = self.column_names.index("amount")
        self.i_time = self.column_names.index("time")
        self.time_index = self.col_by_name["time"].index

        self.orders = [Order(o, self.col_by_name) for o in spec.get("orders", [])]
        if len({o.id for o in self.orders}) != len(self.orders):
            raise InputError("duplicate order ids")

        stripes = [Stripe(s) for s in spec.get("files", spec.get("stripes", []))]
        if len({s.key for s in stripes}) != len(stripes):
            raise InputError("duplicate (file, stripe)")
        self.stripes = sorted(stripes, key=lambda s: s.key)
        for stripe in self.stripes:
            self._validate_stripe(stripe)

        self.budget = spec.get("budget")
        if self.budget is not None and self.budget < 0:
            raise InputError("budget must be non-negative")

        # Slots: every row of every stripe, addressed by (file, stripe, row).
        self.slot_refs = []
        for stripe in self.stripes:
            for row in range(stripe.rows):
                self.slot_refs.append(
                    {"file": stripe.file, "stripe": stripe.stripe, "row": row}
                )

        # Fillings per stripe: every completion of the unknown rows that
        # agrees with the verified rows and the column statistics.
        self.fillings = [self._build_fillings(s) for s in self.stripes]
        self.filling_masks = [
            [tuple(self._row_mask(row) for row in filling) for filling in fills]
            for fills in self.fillings
        ]
        self._world_cache: dict[tuple[int, ...], dict[tuple[int, ...], tuple[int, ...]]] = {}
        self._solve_cache: dict[tuple[int, ...], tuple[int, tuple | None, frozenset, bool]] = {}

    # -- validation and world enumeration ----------------------------------

    def _validate_stripe(self, stripe: Stripe) -> None:
        for name in stripe.stats:
            if name not in self.col_by_name:
                raise InputError(f"stats for unknown column {name!r}")
            stats = stripe.stats[name]
            unknown_keys = set(stats) - {"min", "max", "values", "has_null"}
            if unknown_keys:
                raise InputError(f"unknown stats keys {sorted(unknown_keys)} for {name!r}")
            if "values" in stats and ("min" in stats or "max" in stats):
                raise InputError(f"stats for {name!r}: use either 'values' or min/max")
            col = self.col_by_name[name]
            if "values" in stats:
                for v in stats["values"]:
                    col.position(v)
            if "min" in stats or "max" in stats:
                if "min" not in stats or "max" not in stats:
                    raise InputError(f"stats for {name!r}: need both min and max")
                if col.position(stats["min"]) > col.position(stats["max"]):
                    raise InputError(f"stats for {name!r}: min above max")
            if stats.get("has_null") and not col.nullable:
                raise InputError(f"stats for {name!r}: nulls but column not nullable")
        for row, values in stripe.known.items():
            if set(values) != set(self.column_names):
                raise InputError(
                    f"known row {row} of {stripe.file}#{stripe.stripe} must give every column"
                )
            for name, value in values.items():
                col = self.col_by_name[name]
                if value is None:
                    if not col.nullable:
                        raise InputError(f"null in non-nullable column {name!r}")
                    continue
                col.position(value)
                stats = stripe.stats.get(name)
                if stats is not None:
                    if "values" in stats and repr(value) not in {repr(v) for v in stats["values"]}:
                        raise InputError(f"known row {row} violates 'values' stats of {name!r}")
                    if "min" in stats:
                        pos = col.position(value)
                        if not col.position(stats["min"]) <= pos <= col.position(stats["max"]):
                            raise InputError(f"known row {row} violates min/max stats of {name!r}")
        if stripe.read and len(stripe.known) != stripe.rows:
            raise InputError(
                f"read stripe {stripe.file}#{stripe.stripe} must list all {stripe.rows} rows"
            )

    def _column_domain(self, stripe: Stripe, col: Column) -> list:
        stats = stripe.stats.get(col.name)
        if stats is None:
            domain = list(col.values)
            has_null = col.nullable
        elif "values" in stats:
            allowed = {repr(v) for v in stats["values"]}
            domain = [v for v in col.values if repr(v) in allowed]
            has_null = bool(stats.get("has_null", False))
        else:
            lo = col.position(stats["min"])
            hi = col.position(stats["max"])
            domain = [v for v in col.values if lo <= col.position(v) <= hi]
            has_null = bool(stats.get("has_null", False))
        if has_null:
            domain = domain + [None]
        if not domain:
            raise InputError(f"empty domain for column {col.name!r} in {stripe.file}#{stripe.stripe}")
        return domain

    def _build_fillings(self, stripe: Stripe) -> list[tuple[tuple, ...]]:
        known_rows = {
            r: tuple(values[name] for name in self.column_names)
            for r, values in stripe.known.items()
        }
        if stripe.read:
            return [tuple(known_rows[i] for i in range(stripe.rows))]
        unknown = [i for i in range(stripe.rows) if i not in known_rows]
        domains = [self._column_domain(stripe, c) for c in self.columns]
        row_options = list(product(*domains))
        total = len(row_options) ** max(1, len(unknown))
        if total > MAX_FILLINGS_PER_STRIPE:
            raise InputError(
                f"stripe {stripe.file}#{stripe.stripe} has too many possible fillings "
                f"({total}); this planner only handles small-scale audits"
            )
        fillings = []
        for combo in product(row_options, repeat=len(unknown)):
            full = []
            it = iter(combo)
            for i in range(stripe.rows):
                full.append(known_rows[i] if i in known_rows else next(it))
            full = tuple(full)
            if self._attains_stats(stripe, full):
                fillings.append(full)
        if not fillings:
            raise InputError(
                f"statistics of {stripe.file}#{stripe.stripe} are inconsistent "
                "with the verified rows"
            )
        return fillings

    def _attains_stats(self, stripe: Stripe, rows: tuple[tuple, ...]) -> bool:
        for ci, col in enumerate(self.columns):
            stats = stripe.stats.get(col.name)
            if stats is None or "min" not in stats:
                continue
            present = [row[ci] for row in rows if row[ci] is not None]
            if stats["min"] not in present or stats["max"] not in present:
                return False
        return True

    def _row_mask(self, row: tuple) -> int:
        site = row[self.i_site]
        amount = row[self.i_amount]
        moment = row[self.i_time]
        if site is None or amount is None or moment is None:
            return 0
        moment_i = self.time_index[repr(moment)]
        mask = 0
        for j, order in enumerate(self.orders):
            if (
                order.site == site
                and order.amount == amount
                and order.time_min_i <= moment_i <= order.time_max_i
            ):
                mask |= 1 << j
        return mask

    # -- states and the minimax plan ----------------------------------------

    def _initial_state(self) -> tuple[int, ...]:
        return tuple(0 if s.read else -1 for s in self.stripes)

    def _worlds(self, state: tuple[int, ...]) -> dict[tuple[int, ...], tuple[int, ...]]:
        """Map world signature -> one filling choice realising it."""
        if state in self._world_cache:
            return self._world_cache[state]
        choices = []
        total = 1
        for si, picked in enumerate(state):
            count = 1 if picked != -1 else len(self.fillings[si])
            total *= count
            if total > MAX_WORLDS_PER_STATE:
                raise InputError(
                    "too many possible worlds; this planner only handles small-scale audits"
                )
            choices.append((picked,) if picked != -1 else range(len(self.fillings[si])))
        worlds: dict[tuple[int, ...], tuple[int, ...]] = {}
        for combo in product(*choices):
            masks: list[int] = []
            for si, fi in enumerate(combo):
                masks.extend(self.filling_masks[si][fi])
            signature = tuple(masks)
            if signature not in worlds:
                worlds[signature] = combo
        self._world_cache[state] = worlds
        return worlds

    def _solve(self, state: tuple[int, ...]) -> tuple[int, tuple | None, frozenset, bool]:
        """Return (worst-case remaining cost, next stripe key, confirmed, terminal)."""
        if state in self._solve_cache:
            return self._solve_cache[state]
        n_orders = len(self.orders)
        worlds = self._worlds(state)
        essentials = {sig: _essential_edges(sig, n_orders) for sig in worlds}
        confirmed = frozenset.intersection(*(frozenset(e) for e in essentials.values()))
        if len(set(essentials.values())) == 1:
            result = (0, None, confirmed, True)
        else:
            best_cost = None
            best_key = None
            for si, stripe in enumerate(self.stripes):  # sorted by (file, stripe)
                if state[si] != -1:
                    continue
                worst = 0
                for fi in range(len(self.fillings[si])):
                    next_state = list(state)
                    next_state[si] = fi
                    cost = self._solve(tuple(next_state))[0]
                    if cost > worst:
                        worst = cost
                total = stripe.cost + worst
                if best_cost is None or total < best_cost:
                    best_cost = total
                    best_key = stripe.key
            result = (best_cost, best_key, confirmed, False)
        self._solve_cache[state] = result
        return result

    # -- reporting -----------------------------------------------------------

    def _pair(self, order_i: int, slot_i: int) -> dict:
        return {"order": self.orders[order_i].id, "receipt": dict(self.slot_refs[slot_i])}

    def _witness(self, signature: tuple[int, ...], combo: tuple[int, ...]) -> dict:
        rows = []
        for si, fi in enumerate(combo):
            stripe = self.stripes[si]
            filling = self.fillings[si][fi]
            for r, values in enumerate(filling):
                if stripe.read:
                    status = "read"
                elif r in stripe.known:
                    status = "verified"
                else:
                    status = "assumed"
                rows.append(
                    {
                        "file": stripe.file,
                        "stripe": stripe.stripe,
                        "row": r,
                        "status": status,
                        "values": dict(zip(self.column_names, values)),
                    }
                )
        n_orders = len(self.orders)
        return {
            "rows": rows,
            "matching": [
                self._pair(o, s) for o, s in _one_matching(signature, n_orders)
            ],
            "essential_pairs": [
                self._pair(o, s) for o, s in _essential_edges(signature, n_orders)
            ],
        }

    def plan(self) -> dict:
        n_orders = len(self.orders)
        state0 = self._initial_state()
        cost, next_key, confirmed, terminal = self._solve(state0)
        worlds = self._worlds(state0)

        confirmed_pairs = [
            self._pair(o, s)
            for o, s in sorted(
                confirmed, key=lambda p: (self.orders[p[0]].id, *self.slot_refs[p[1]].values())
            )
        ]
        confirmed_orders = {o for o, _ in confirmed}
        pending = [o.id for i, o in enumerate(self.orders) if i not in confirmed_orders]

        result = {
            "confirmed_pairs": confirmed_pairs,
            "pending_orders": pending,
            "terminal": terminal,
            "worst_case_remaining_cost": cost,
            "budget": self.budget,
            "budget_sufficient": self.budget is None or cost <= self.budget,
            "next_read": None
            if terminal
            else {"file": next_key[0], "stripe": next_key[1], "cost": self._cost_of(next_key)},
        }

        if not terminal and not result["budget_sufficient"]:
            ambiguous = []
            for i, order in enumerate(self.orders):
                if i in confirmed_orders:
                    continue
                if any(i in _matchable_orders(sig, n_orders) for sig in worlds):
                    ambiguous.append(order.id)
            essentials = {sig: _essential_edges(sig, n_orders) for sig in worlds}
            signatures = list(worlds)
            first = signatures[0]
            second = next(s for s in signatures[1:] if essentials[s] != essentials[first])
            result["ambiguity"] = {
                "orders": ambiguous,
                "witnesses": [
                    self._witness(first, worlds[first]),
                    self._witness(second, worlds[second]),
                ],
            }
        return result

    def _cost_of(self, key) -> int:
        for stripe in self.stripes:
            if stripe.key == key:
                return stripe.cost
        raise KeyError(key)


def plan(spec: dict) -> dict:
    return Planner(spec).plan()


def main(argv: list[str]) -> int:
    try:
        if len(argv) > 1:
            with open(argv[1], encoding="utf-8") as handle:
                spec = json.load(handle)
        else:
            spec = json.load(sys.stdin)
        result = plan(spec)
    except InputError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
