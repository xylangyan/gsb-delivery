"""Provides quota-constrained weighted allocation of orders to options.

This module implements batch allocation drills: every order picks exactly one
of its allowed options (for example, a receiving site) with a positive integer
weight, while the whole batch must satisfy exact per-dimension quotas (for
example, per supplier, per site and per contract group).

Every feasible complete batch is drawn with probability proportional to the
product of the original per-order weights, which a naive "pick the next order
by the remaining quota" strategy does **not** achieve. Feasibility is checked
upfront, so an impossible specification fails before a single row is produced,
with a verifiable description of the real quota conflict.
"""

import dataclasses
import sys
import typing as t
from fractions import Fraction

from mimesis import random as _random
from mimesis.exceptions import QuotaConflictError
from mimesis.providers.base import BaseProvider
from mimesis.types import MissingSeed


__all__ = [
    "Allocation",
    "AllocationPlan",
    "Order",
    "Outcome",
    "QuotaConflict",
    "TraceEntry",
]

#: Default name of the dimension the orders are assigned to.
DEFAULT_OPTION_DIMENSION: t.Final[str] = "site"

#: Default upper bound for :meth:`AllocationPlan.outcomes`.
DEFAULT_OUTCOME_LIMIT: t.Final[int] = 4096

_PLAN_SEED_PREFIX: t.Final[str] = "mimesis.allocation"

_RESERVED_ORDER_KEYS: t.Final[frozenset[str]] = frozenset(
    {"id", "options", "attributes"}
)

#: Layers of weighted completion counts, see ``AllocationPlan``.
_Layers = list[dict[tuple[int, ...], tuple[int, int]]]


def _sorted_items(mapping: t.Mapping[t.Any, t.Any]) -> tuple[t.Any, ...]:
    """Return the items of a mapping in a deterministic order."""
    return tuple(sorted(mapping.items(), key=repr))


@dataclasses.dataclass(frozen=True)
class Order:
    """A single order taking part in an allocation plan.

    :ivar id: Unique identifier of the order.
    :ivar options: Mapping of allowed options (e.g. sites) to positive
        integer weights.
    :ivar attributes: Extra attributes of the order (e.g. ``supplier`` or
        ``contract_group``) that quota dimensions may refer to.
    """

    id: t.Hashable
    options: dict[t.Hashable, int]
    attributes: dict[str, t.Hashable] = dataclasses.field(default_factory=dict)


class TraceEntry(t.NamedTuple):
    """Provenance of a single order inside a complete batch."""

    order: t.Hashable
    option: t.Hashable
    weight: int


class Outcome(t.NamedTuple):
    """A single feasible complete batch with its probability and provenance."""

    assignment: dict[t.Hashable, t.Hashable]
    weight: int
    probability: Fraction
    trace: tuple[TraceEntry, ...]


@dataclasses.dataclass(frozen=True)
class QuotaConflict:
    """A verifiable description of why the declared quotas cannot be met.

    Kinds of conflicts:

    - ``"total"``: the quotas of the option dimension do not add up to the
      number of orders.
    - ``"attribute"``: the declared quotas of an attribute dimension (e.g.
      ``supplier``) do not match the actual orders.
    - ``"capacity"``: a group of orders can only use a set of options whose
      combined quota is smaller than the number of orders in the group
      (a Hall-type violation).
    """

    kind: str
    message: str
    orders: tuple[t.Hashable, ...] = ()
    options: tuple[t.Hashable, ...] = ()
    required: int | None = None
    available: int | None = None
    dimension: str | None = None
    declared: dict[t.Hashable, int] | None = None
    actual: dict[t.Hashable, int] | None = None

    def __str__(self) -> str:
        return self.message

    def verify(
        self,
        orders: t.Iterable[Order | t.Mapping[str, t.Any]],
        quotas: t.Mapping[str, t.Mapping[t.Hashable, int]],
        *,
        option_dimension: str = DEFAULT_OPTION_DIMENSION,
    ) -> bool:
        """Independently re-check this conflict against the original inputs.

        :param orders: The orders the plan was created with.
        :param quotas: The quotas the plan was created with.
        :param option_dimension: Name of the dimension orders are assigned to.
        :return: True if the conflict still holds for the given inputs.
        """
        normalized = _normalize_orders(orders)
        normalized_quotas = _normalize_quotas(quotas)

        if self.kind == "total":
            declared_total = sum(normalized_quotas.get(option_dimension, {}).values())
            return (
                self.required == declared_total
                and self.available == len(normalized)
                and self.required != self.available
            )

        if self.kind == "attribute" and self.dimension is not None:
            actual = _attribute_counts(normalized, self.dimension)
            declared = normalized_quotas.get(self.dimension, {})
            return (
                self.declared == declared
                and self.actual == actual
                and declared != actual
            )

        if self.kind == "capacity":
            quota_table = normalized_quotas.get(option_dimension, {})
            by_id = {order.id: order for order in normalized}
            try:
                subset = [by_id[order_id] for order_id in self.orders]
            except KeyError:
                return False
            reachable: set[t.Hashable] = set()
            for order in subset:
                reachable |= {
                    option for option in order.options if quota_table.get(option, 0) > 0
                }
            combined_quota = sum(quota_table[option] for option in reachable)
            return (
                set(self.options) == reachable
                and self.required == len(subset)
                and self.available == combined_quota
                and self.required > self.available
            )

        return False


def _coerce_order(item: Order | t.Mapping[str, t.Any]) -> Order:
    """Convert a single order specification into an :class:`Order`."""
    if isinstance(item, Order):
        order_id = item.id
        raw_options: t.Any = item.options
        raw_attributes: t.Any = item.attributes
    elif isinstance(item, t.Mapping):
        if "id" not in item or "options" not in item:
            raise ValueError("Every order mapping must define 'id' and 'options'.")
        order_id = item["id"]
        raw_options = item["options"]
        raw_attributes = dict(item.get("attributes") or {})
        for key in set(item) - _RESERVED_ORDER_KEYS:
            raw_attributes.setdefault(key, item[key])
    else:
        raise TypeError(
            f"Orders must be Order instances or mappings, got {type(item).__name__!r}."
        )

    if not isinstance(raw_options, t.Mapping):
        raise TypeError(
            f"Options of order {order_id!r} must be a mapping of "
            "option to positive integer weight."
        )
    if not isinstance(raw_attributes, t.Mapping):
        raise TypeError(f"Attributes of order {order_id!r} must be a mapping.")
    return Order(
        id=order_id,
        options=dict(raw_options),
        attributes=dict(raw_attributes),
    )


def _normalize_orders(
    orders: t.Iterable[Order | t.Mapping[str, t.Any]],
) -> tuple[Order, ...]:
    """Validate and normalize order specifications into :class:`Order` tuples."""
    normalized = []
    for item in orders:
        order = _coerce_order(item)
        if not order.options:
            raise ValueError(f"Order {order.id!r} must allow at least one option.")
        for option, weight in order.options.items():
            if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
                raise ValueError(
                    f"Weight of option {option!r} for order {order.id!r} must be "
                    f"a positive integer, got {weight!r}."
                )
        normalized.append(order)

    ids = [order.id for order in normalized]
    if len(set(ids)) != len(ids):
        raise ValueError("Order ids must be unique.")
    return tuple(normalized)


def _normalize_quotas(
    quotas: t.Mapping[str, t.Mapping[t.Hashable, int]],
) -> dict[str, dict[t.Hashable, int]]:
    """Validate and normalize the quota specification."""
    if not isinstance(quotas, t.Mapping):
        raise TypeError("Quotas must be a mapping of dimension to value counts.")
    normalized: dict[str, dict[t.Hashable, int]] = {}
    for dimension, table in quotas.items():
        if not isinstance(dimension, str):
            raise TypeError("Quota dimension names must be strings.")
        if not isinstance(table, t.Mapping):
            raise TypeError(
                f"Quotas for dimension {dimension!r} must be a mapping of "
                "value to exact count."
            )
        normalized_table = {}
        for value, count in table.items():
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError(
                    f"Quota of {value!r} in dimension {dimension!r} must be a "
                    f"non-negative integer, got {count!r}."
                )
            normalized_table[value] = count
        normalized[dimension] = normalized_table
    return normalized


def _attribute_counts(
    orders: tuple[Order, ...],
    dimension: str,
) -> dict[t.Hashable, int]:
    """Count the actual attribute values of the orders for a dimension."""
    counts: dict[t.Hashable, int] = {}
    for order in orders:
        value = order.attributes.get(dimension)
        counts[value] = counts.get(value, 0) + 1
    return counts


def _attribute_conflicts(
    orders: tuple[Order, ...],
    quotas: dict[str, dict[t.Hashable, int]],
    option_dimension: str,
) -> list[QuotaConflict]:
    """Collect verifiable conflicts for every non-option quota dimension."""
    conflicts = []
    for dimension, table in sorted(quotas.items()):
        if dimension == option_dimension:
            continue
        actual = _attribute_counts(orders, dimension)
        if actual == table:
            continue
        differences = sorted(
            {
                value: (table.get(value, 0), actual.get(value, 0))
                for value in set(table) | set(actual)
                if table.get(value, 0) != actual.get(value, 0)
            }.items(),
            key=repr,
        )
        conflicts.append(
            QuotaConflict(
                kind="attribute",
                message=(
                    f"dimension {dimension!r} declares {table!r} but "
                    f"the orders provide {actual!r} "
                    f"(differences {differences!r})"
                ),
                dimension=dimension,
                declared=dict(table),
                actual=actual,
            )
        )
    return conflicts


def _total_conflict(
    orders: tuple[Order, ...],
    option_quotas: dict[t.Hashable, int],
    option_dimension: str,
) -> QuotaConflict | None:
    """Check that the option quotas add up to the number of orders."""
    declared_total = sum(option_quotas.values())
    if declared_total == len(orders):
        return None
    return QuotaConflict(
        kind="total",
        message=(
            f"dimension {option_dimension!r} requires "
            f"{declared_total} order(s) in total, but "
            f"{len(orders)} order(s) were declared"
        ),
        required=declared_total,
        available=len(orders),
        dimension=option_dimension,
    )


def _decrement(remaining: tuple[int, ...], index: int) -> tuple[int, ...]:
    """Return a copy of the remaining-quota vector with one slot consumed."""
    return (*remaining[:index], remaining[index] - 1, *remaining[index + 1 :])


def _increment(remaining: tuple[int, ...], index: int) -> tuple[int, ...]:
    """Return a copy of the remaining-quota vector with one slot restored."""
    return (*remaining[:index], remaining[index] + 1, *remaining[index + 1 :])


def _maximum_matching(adjacency: list[list[int]], slot_count: int) -> list[int]:
    """Compute a maximum matching of orders to unit-capacity slots.

    Returns a list ``match`` where ``match[slot]`` is the matched order
    index or ``-1``.
    """
    match = [-1] * slot_count

    sys.setrecursionlimit(max(sys.getrecursionlimit(), 4 * (len(adjacency) + 1) + 100))

    def augment(order_index: int, seen: list[bool]) -> bool:
        for slot in adjacency[order_index]:
            if seen[slot]:
                continue
            seen[slot] = True
            if match[slot] == -1 or augment(match[slot], seen):
                match[slot] = order_index
                return True
        return False

    for order_index in range(len(adjacency)):
        augment(order_index, [False] * slot_count)
    return match


def _capacity_conflict(
    orders: tuple[Order, ...],
    option_quotas: dict[t.Hashable, int],
    option_dimension: str,
) -> QuotaConflict | None:
    """Check feasibility and build a verifiable Hall-type conflict.

    Returns ``None`` when the quotas are satisfiable, otherwise a conflict
    certifying a subset of orders whose allowed options have a combined
    quota smaller than the number of orders in the subset.
    """
    options = tuple(sorted(option_quotas, key=repr))
    option_index = {option: i for i, option in enumerate(options)}
    slot_option: list[int] = []
    for option in options:
        slot_option.extend([option_index[option]] * option_quotas[option])
    adjacency: list[list[int]] = []
    for order in orders:
        slots: list[int] = []
        for option in order.options:
            base = sum(option_quotas[o] for o in options[: option_index[option]])
            slots.extend(range(base, base + option_quotas[option]))
        adjacency.append(slots)

    match = _maximum_matching(adjacency, len(slot_option))
    if sum(1 for matched in match if matched != -1) == len(orders):
        return None

    # Extract a Hall-type violator: the orders reachable from unmatched
    # orders in the residual graph can only use the reachable slots, whose
    # combined quota is provably smaller than the number of these orders.
    matched_orders = set(match)
    reachable_orders = {
        index for index in range(len(orders)) if index not in matched_orders
    }
    reachable_slots: set[int] = set()
    stack = list(reachable_orders)
    while stack:
        order_index = stack.pop()
        for slot in adjacency[order_index]:
            if slot in reachable_slots or match[slot] == order_index:
                continue
            reachable_slots.add(slot)
            other = match[slot]
            if other != -1 and other not in reachable_orders:
                reachable_orders.add(other)
                stack.append(other)

    involved = sorted((orders[index].id for index in reachable_orders), key=repr)
    involved_options = tuple(
        sorted({options[slot_option[slot]] for slot in reachable_slots}, key=repr)
    )
    required = len(involved)
    available = sum(option_quotas[option] for option in involved_options)
    message = (
        f"{required} order(s) {involved!r} can only use "
        f"{option_dimension}(s) {list(involved_options)!r} whose combined "
        f"quota is {available}"
    )
    return QuotaConflict(
        kind="capacity",
        message=message,
        orders=tuple(involved),
        options=involved_options,
        required=required,
        available=available,
        dimension=option_dimension,
    )


class AllocationPlan:
    """A validated, deterministic allocation plan for one batch of orders.

    The plan is created by :meth:`Allocation.plan` after the quotas have
    been verified to be satisfiable. The actual assignment is computed at
    most once, from a private random stream derived from the provider seed
    and the plan specification, so:

    - re-creating the plan with the same seed and the same inputs reproduces
      the same batch,
    - reading any batch slice (page) first does not change the assignment,
    - other providers sharing the same seed are not disturbed.
    """

    def __init__(
        self,
        *,
        orders: tuple[Order, ...],
        quotas: dict[str, dict[t.Hashable, int]],
        option_dimension: str,
        constrained: bool,
        random: _random.Random,
    ) -> None:
        self._orders = orders
        self._quotas = quotas
        self._option_dimension = option_dimension
        self._constrained = constrained
        self._random = random

        if constrained:
            self._options = tuple(sorted(quotas[option_dimension], key=repr))
            self._initial = tuple(
                quotas[option_dimension][option] for option in self._options
            )
        else:
            self._options = ()
            self._initial = ()
        self._option_index = {option: i for i, option in enumerate(self._options)}
        self._order_options: list[tuple[tuple[int, int, t.Hashable], ...]] = []
        for order in orders:
            entries = []
            for option, weight in sorted(order.options.items(), key=repr):
                entries.append((self._option_index.get(option, -1), weight, option))
            self._order_options.append(tuple(entries))

        self._layers: _Layers | None = None
        self._total_weight = 0
        self._outcome_count = 0
        self._assignment: dict[t.Hashable, t.Hashable] | None = None

    @property
    def orders(self) -> tuple[Order, ...]:
        """The orders of this plan, in declaration order."""
        return self._orders

    @property
    def quotas(self) -> dict[str, dict[t.Hashable, int]]:
        """The normalized quotas of this plan."""
        return {dimension: dict(table) for dimension, table in self._quotas.items()}

    @property
    def option_dimension(self) -> str:
        """The name of the dimension the orders are assigned to."""
        return self._option_dimension

    def __len__(self) -> int:
        return len(self._orders)

    def _ensure_layers(self) -> _Layers:
        """Compute, for every prefix of orders, weighted completion counts.

        ``layers[i][remaining]`` holds ``(total_weight, count)`` of all
        feasible completions of orders ``i..n-1`` under the remaining quotas.
        """
        if self._layers is None:
            zero = (0,) * len(self._options)
            layers: _Layers = [{} for _ in range(len(self._orders) + 1)]
            layers[len(self._orders)] = {zero: (1, 1)}
            for i in range(len(self._orders) - 1, -1, -1):
                current: dict[tuple[int, ...], tuple[int, int]] = {}
                for remaining, (weight, count) in layers[i + 1].items():
                    for option_index, option_weight, _ in self._order_options[i]:
                        if self._constrained:
                            if remaining[option_index] >= self._initial[option_index]:
                                continue
                            key = _increment(remaining, option_index)
                        else:
                            key = remaining
                        prev_weight, prev_count = current.get(key, (0, 0))
                        current[key] = (
                            prev_weight + option_weight * weight,
                            prev_count + count,
                        )
                layers[i] = current
            self._layers = layers
            self._total_weight, self._outcome_count = layers[0].get(
                self._initial, (0, 0)
            )
        return self._layers

    @property
    def total_weight(self) -> int:
        """Total weight of all feasible complete batches."""
        self._ensure_layers()
        return self._total_weight

    @property
    def outcome_count(self) -> int:
        """Number of distinct feasible complete batches."""
        self._ensure_layers()
        return self._outcome_count

    def _draw_assignment(self) -> dict[t.Hashable, t.Hashable]:
        """Draw the complete assignment once, proportional to the weights."""
        layers = self._ensure_layers()
        remaining = self._initial
        assignment: dict[t.Hashable, t.Hashable] = {}
        for i, order in enumerate(self._orders):
            option_indices = []
            option_values = []
            weights = []
            for option_index, option_weight, option in self._order_options[i]:
                if self._constrained:
                    if remaining[option_index] == 0:
                        continue
                    key: tuple[int, ...] = _decrement(remaining, option_index)
                else:
                    key = remaining
                completion = layers[i + 1].get(key)
                if completion is None:
                    # This option cannot be completed into a full batch.
                    continue
                completion_weight, _ = completion
                option_indices.append(option_index)
                option_values.append(option)
                weights.append(option_weight * completion_weight)
            picked = self._random.choices(
                range(len(option_values)), weights=weights, k=1
            )[0]
            assignment[order.id] = option_values[picked]
            if self._constrained:
                remaining = _decrement(remaining, option_indices[picked])
        return assignment

    @property
    def assignment(self) -> dict[t.Hashable, t.Hashable]:
        """The realized assignment of order ids to options."""
        if self._assignment is None:
            self._assignment = self._draw_assignment()
        return dict(self._assignment)

    @property
    def trace(self) -> tuple[TraceEntry, ...]:
        """Provenance of the realized batch: order, option and weight."""
        assignment = self.assignment
        return tuple(
            TraceEntry(
                order=order.id,
                option=assignment[order.id],
                weight=order.options[assignment[order.id]],
            )
            for order in self._orders
        )

    def _row(self, order: Order) -> dict[str, t.Any]:
        assignment = self.assignment
        row: dict[str, t.Any] = dict(order.attributes)
        row["order"] = order.id
        row[self._option_dimension] = assignment[order.id]
        row["weight"] = order.options[assignment[order.id]]
        return row

    def rows(self, start: int = 0, stop: int | None = None) -> list[dict[str, t.Any]]:
        """Read a batch slice of the final table.

        Any slice may be requested in any order and any number of times:
        the underlying assignment is computed once and never changes.

        :param start: Index of the first order to include.
        :param stop: Index after the last order to include (default: all).
        :return: One row per order, with its attributes, the assigned
            option and the weight that option contributed.
        """
        return [self._row(order) for order in self._orders[slice(start, stop)]]

    def __iter__(self) -> t.Iterator[dict[str, t.Any]]:
        return iter(self.rows())

    def _enumerate(self) -> list[tuple[tuple[tuple[t.Hashable, int], ...], int]]:
        """Walk the layers and collect every feasible batch with its weight."""
        layers = self._ensure_layers()
        results = []
        stack: list[
            tuple[int, tuple[int, ...], int, tuple[tuple[t.Hashable, int], ...]]
        ] = [(0, self._initial, 1, ())]
        while stack:
            index, remaining, weight, path = stack.pop()
            if index == len(self._orders):
                results.append((path, weight))
                continue
            for option_index, option_weight, option in self._order_options[index]:
                if self._constrained:
                    if remaining[option_index] == 0:
                        continue
                    next_remaining: tuple[int, ...] = _decrement(
                        remaining, option_index
                    )
                    if next_remaining not in layers[index + 1]:
                        # This option cannot be completed into a full batch.
                        continue
                else:
                    next_remaining = remaining
                stack.append(
                    (
                        index + 1,
                        next_remaining,
                        weight * option_weight,
                        (*path, (option, option_weight)),
                    )
                )
        return results

    def outcomes(
        self, limit: int | None = DEFAULT_OUTCOME_LIMIT
    ) -> tuple[Outcome, ...]:
        """Enumerate every feasible complete batch with its probability.

        Intended for small samples: every outcome carries its exact
        probability (the product of the per-order weights divided by the
        total weight) and its provenance.

        :param limit: Maximum number of outcomes to enumerate. Pass
            ``None`` to disable the guard.
        :raises ValueError: If the number of outcomes exceeds ``limit``.
        :return: All feasible outcomes, heaviest first.
        """
        self._ensure_layers()
        if limit is not None and self._outcome_count > limit:
            raise ValueError(
                f"There are {self._outcome_count} feasible outcomes, which "
                f"exceeds the limit of {limit}. Pass limit=None to "
                "enumerate all of them."
            )
        outcomes = []
        for path, weight in self._enumerate():
            assignment = {
                order.id: option
                for order, (option, _) in zip(self._orders, path, strict=True)
            }
            trace = tuple(
                TraceEntry(order=order.id, option=option, weight=option_weight)
                for order, (option, option_weight) in zip(
                    self._orders, path, strict=True
                )
            )
            outcomes.append(
                Outcome(
                    assignment=assignment,
                    weight=weight,
                    probability=Fraction(weight, self._total_weight),
                    trace=trace,
                )
            )
        outcomes.sort(key=lambda outcome: (-outcome.weight, repr(outcome.trace)))
        return tuple(outcomes)

    def probability(self, assignment: t.Mapping[t.Hashable, t.Hashable]) -> Fraction:
        """Exact probability of a given complete assignment.

        :param assignment: Mapping of every order id to an allowed option.
        :raises ValueError: If the assignment mentions unknown orders or
            options, or does not cover every order.
        :return: The exact probability, zero if the assignment violates
            the quotas.
        """
        self._ensure_layers()
        by_id = {order.id: order for order in self._orders}
        unknown = set(assignment) - set(by_id)
        if unknown:
            raise ValueError(
                f"Unknown order ids in assignment: {sorted(unknown, key=repr)!r}."
            )
        missing = set(by_id) - set(assignment)
        if missing:
            raise ValueError(
                f"Assignment misses orders: {sorted(missing, key=repr)!r}."
            )
        weight = 1
        counts = dict.fromkeys(self._options, 0)
        for order in self._orders:
            option = assignment[order.id]
            if option not in order.options:
                raise ValueError(
                    f"Option {option!r} is not allowed for order {order.id!r}."
                )
            weight *= order.options[option]
            if self._constrained:
                counts[option] += 1
        if self._constrained and counts != self._quotas[self._option_dimension]:
            return Fraction(0)
        return Fraction(weight, self._total_weight)

    def explain(self) -> Outcome:
        """The realized batch as an outcome: probability and provenance."""
        assignment = self.assignment
        trace = self.trace
        weight = 1
        for entry in trace:
            weight *= entry.weight
        return Outcome(
            assignment=assignment,
            weight=weight,
            probability=Fraction(weight, self.total_weight),
            trace=trace,
        )


class Allocation(BaseProvider):
    """Class for allocating orders to options under exact quotas.

    Every order declares the options it may use (e.g. receiving sites) with
    a positive integer weight each. The quotas declare the exact number of
    orders per value of every dimension (e.g. ``site``, ``supplier``,
    ``contract_group``). Each feasible complete batch is drawn with
    probability proportional to the product of the per-order weights.

    >>> from mimesis.providers import Allocation
    >>> allocation = Allocation(seed=42)
    >>> plan = allocation.plan(
    ...     orders=[
    ...         {"id": "A", "supplier": "S1", "options": {"X": 3, "Y": 1}},
    ...         {"id": "B", "supplier": "S2", "options": {"X": 4, "Y": 1}},
    ...     ],
    ...     quotas={"site": {"X": 1, "Y": 1}},
    ... )
    >>> sorted(plan.assignment)
    ['A', 'B']
    """

    class Meta:
        name = "allocation"

    def _plan_random(
        self,
        option_dimension: str,
        orders: tuple[Order, ...],
        quotas: dict[str, dict[t.Hashable, int]],
    ) -> _random.Random:
        """Derive a private random stream for a plan.

        With a seed, the stream depends only on the seed and the plan
        specification, so reopening the same plan reproduces the same batch
        and other providers are not disturbed.
        """
        canonical = repr(
            (
                option_dimension,
                tuple(
                    (
                        order.id,
                        _sorted_items(order.attributes),
                        _sorted_items(order.options),
                    )
                    for order in orders
                ),
                tuple(
                    sorted(
                        (
                            (dimension, _sorted_items(table))
                            for dimension, table in quotas.items()
                        ),
                        key=repr,
                    )
                ),
            )
        )
        seed: t.Any = self.seed
        if seed is MissingSeed or seed is None:
            seed = _random.global_seed
        plan_random = _random.Random()
        if seed is not MissingSeed and seed is not None:
            plan_random.seed(f"{_PLAN_SEED_PREFIX}:{seed!r}:{canonical}")
        return plan_random

    def plan(
        self,
        orders: t.Iterable[Order | t.Mapping[str, t.Any]],
        quotas: t.Mapping[str, t.Mapping[t.Hashable, int]] | None = None,
        *,
        option_dimension: str = DEFAULT_OPTION_DIMENSION,
    ) -> AllocationPlan:
        """Create a validated allocation plan for a batch of orders.

        The quotas are verified upfront: if no complete batch can satisfy
        them, a :class:`QuotaConflictError` is raised before anything is
        generated, carrying every verifiable conflict.

        :param orders: The orders to allocate. Each order is either an
            :class:`Order` or a mapping with ``id`` and ``options`` (a
            mapping of allowed option to positive integer weight); any
            other key becomes an attribute of the order.
        :param quotas: Mapping of dimension name to a mapping of value to
            exact count. The option dimension constrains the assignment;
            every other dimension must match the orders exactly. Options
            without a declared quota count as zero. If the option dimension
            is not declared at all, every allowed option may be used
            without an upper bound.
        :param option_dimension: Name of the dimension the orders are
            assigned to (default: ``"site"``).
        :raises TypeError: For malformed orders or quotas.
        :raises ValueError: For invalid weights or counts.
        :raises QuotaConflictError: If the quotas cannot be satisfied.
        :return: A validated, deterministic plan for the whole batch.
        """
        normalized_orders = _normalize_orders(orders)
        normalized_quotas = _normalize_quotas(quotas if quotas is not None else {})

        constrained = option_dimension in normalized_quotas
        if constrained:
            # Options without a declared quota may not be used at all.
            option_quotas = normalized_quotas[option_dimension]
            for order in normalized_orders:
                for option in order.options:
                    option_quotas.setdefault(option, 0)

            conflicts = _attribute_conflicts(
                normalized_orders, normalized_quotas, option_dimension
            )
            total = _total_conflict(normalized_orders, option_quotas, option_dimension)
            if total is not None:
                conflicts.append(total)
            if conflicts:
                raise QuotaConflictError(conflicts)

            capacity = _capacity_conflict(
                normalized_orders, option_quotas, option_dimension
            )
            if capacity is not None:
                raise QuotaConflictError([capacity])
        else:
            # No quotas declared for the option dimension: every allowed
            # option may be used without an upper bound.
            conflicts = _attribute_conflicts(
                normalized_orders, normalized_quotas, option_dimension
            )
            if conflicts:
                raise QuotaConflictError(conflicts)

        return AllocationPlan(
            orders=normalized_orders,
            quotas=normalized_quotas,
            option_dimension=option_dimension,
            constrained=constrained,
            random=self._plan_random(
                option_dimension, normalized_orders, normalized_quotas
            ),
        )
