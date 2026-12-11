import random
from bisect import bisect_right
from itertools import accumulate
from itertools import chain
from typing import TYPE_CHECKING
from typing import Any
from typing import TypeAlias
from typing import cast

from statemachine.callbacks import CallbackGroup
from statemachine.callbacks import CallbackPriority
from statemachine.exceptions import InvalidDefinition
from statemachine.transition_list import TransitionList

if TYPE_CHECKING:
    from statemachine.event_data import EventData
    from statemachine.state import State
    from statemachine.statemachine import StateChart
    from statemachine.transition import Transition


class _WeightedGroup:
    """Holds weights and a shared random.Random instance for a group of weighted transitions.

    When the first transition's cond (index 0) is evaluated, it rolls the dice and caches
    the selected index. Subsequent conds check against the cache.
    """

    def __init__(self, weights: list[float], seed: "int | float | str | None" = None):
        self.weights = weights
        self.rng = random.Random(seed)
        self._selected: "int | None" = None
        self._population = list(range(len(weights)))

    def select(self) -> int:
        """Roll the dice and cache the selected index."""
        self._selected = self.rng.choices(self._population, weights=self.weights, k=1)[0]
        return self._selected

    @property
    def selected(self) -> "int | None":
        return self._selected


def _make_weighted_cond(index: int, group: _WeightedGroup, weight: float, total_weight: float):
    """Create a weighted condition callable for a specific transition index.

    Returns a function that, when called, returns True only for the selected weighted
    transition. Index 0 rolls the dice; other indices check against the cached selection.
    """
    pct = weight / total_weight * 100

    def weighted_cond() -> bool:
        if index == 0:
            selected = group.select()
        elif group.selected is None:
            selected = group.select()
        else:
            selected = group.selected
        return selected == index

    weighted_cond.__name__ = f"weight={weight} ({pct:.0f}%)"
    weighted_cond.__qualname__ = f"_weighted_cond_{index}_{id(group)}"
    return weighted_cond


# Type alias for a weighted destination:
#   (target, weight)  or  (target, weight, kwargs_dict)
# where ``target`` is a single State or a list/tuple of States (multi-target
# transition, e.g. one branch covering several parallel regions).
_WeightedTarget: TypeAlias = "State | list[State] | tuple[State, ...]"
_WeightedDest: TypeAlias = (
    tuple[_WeightedTarget, int | float] | tuple[_WeightedTarget, int | float, dict[str, Any]]
)


def to(target: "_WeightedTarget", weight: "int | float", **kwargs: Any) -> _WeightedDest:
    """Build a weighted destination with transition keyword arguments.

    Syntactic sugar that returns a ``(target, weight, kwargs)`` tuple, allowing
    transition options (``cond``, ``unless``, ``before``, ``on``, ``after``, …) to be
    passed as natural keyword arguments instead of a dict.

    For simple cases without extra options, a plain ``(target, weight)`` tuple works
    just as well — ``to()`` is only needed when you want to add transition kwargs.

    Args:
        target: The destination state, or a list/tuple of states for a multi-target
            branch (e.g. one branch entering states of several parallel regions).
        weight: A positive number representing the relative weight.
        **kwargs: Keyword arguments forwarded to ``source.to(target, **kwargs)``.

    Returns:
        A ``(target, weight, kwargs)`` tuple accepted by :func:`weighted_transitions`.

    Example::

        move = weighted_transitions(
            standing,
            to(walk, 70),
            to(run, 30, cond="has_energy", on="start_running"),
            seed=42,
        )

    """
    return (target, weight, kwargs)


def _validate_dest(i: int, item: Any) -> "tuple[State | list[State], float, dict[str, Any]]":
    """Validate and normalize a single ``(target, weight[, kwargs])`` tuple."""
    from statemachine.state import State

    if not isinstance(item, tuple) or len(item) not in (2, 3):
        raise TypeError(
            f"Destination {i} must be a (target_state, weight) or "
            f"(target_state, weight, kwargs) tuple, got {type(item).__name__}"
        )

    if len(item) == 2:
        target, weight = item
        kwargs: dict[str, Any] = {}
    else:
        target, weight, kwargs = item
        if not isinstance(kwargs, dict):
            raise TypeError(
                f"Destination {i}: third element must be a dict of "
                f"transition kwargs, got {type(kwargs).__name__}"
            )

    targets = target if isinstance(target, (list, tuple)) else [target]
    if not targets:
        raise ValueError(f"Destination {i}: multi-target must have at least one State")
    for element in targets:
        if not isinstance(element, State):
            raise TypeError(
                f"Destination {i}: first element must be a State, got {type(element).__name__}"
            )
    if isinstance(target, tuple):
        target = list(target)

    if not isinstance(weight, (int, float)):
        raise TypeError(
            f"Destination {i}: weight must be a positive number, got {type(weight).__name__}"
        )
    if weight <= 0:
        raise ValueError(f"Destination {i}: weight must be positive, got {weight}")

    return target, float(weight), kwargs


class _LotteryState:
    """Per state machine instance draw state of a :ref:`WeightedLottery`.

    Kept on the machine instance (never on the class), so two machines never
    borrow each other's random sequence — not even while one of them is still
    processing an event.
    """

    __slots__ = (
        "rng",
        "cached_sequence",
        "cached_selection",
        "draws",
        "last_index",
        "last_weight",
    )

    def __init__(self, seed: "int | float | str | bytes | bytearray | None"):
        self.rng = random.Random(seed)
        self.cached_sequence = -1
        self.cached_selection: "int | None" = None
        self.draws = 0
        self.last_index: "int | None" = None
        self.last_weight: "float | None" = None


_UNSET = object()
"""Sentinel for the not-yet-computed common-region scope of a lottery."""


class WeightedLottery:
    """Coordinates eligibility-aware weighted draws for one event.

    Unlike the default weighted transitions, a lottery:

    - consumes a draw **only** when the event actually fires and at least one
      branch is processable — previews (``enabled_events``) and "cannot process"
      reports never consume a draw;
    - renormalizes the weights over the branches that are currently processable
      (guards pass and the targets stay inside the common region);
    - keeps an independent random sequence per state machine instance.

    Args:
        seed: Optional seed for the per-instance random number generator.
    """

    def __init__(self, seed: "int | float | str | bytes | bytearray | None" = None):
        self.seed = seed
        self._weights: list[float] = []
        self._transitions: "list[Transition]" = []
        self._source: "State | None" = None
        self._scope: Any = _UNSET

    def __repr__(self):
        return f"{type(self).__name__}(seed={self.seed!r})"

    def _bind(self, source: "State", weights: list[float], transitions: "list[Transition]"):
        if self._source is not None:
            raise ValueError(
                "This WeightedLottery is already bound to a weighted_transitions() call"
            )
        self._source = source
        self._weights = list(weights)
        self._transitions = list(transitions)

    def draws(self, machine: "StateChart") -> int:
        """How many draws this machine instance actually consumed."""
        return self._state_for(machine).draws

    def last_weight(self, machine: "StateChart") -> "float | None":
        """Ticket weight used by the last draw of this machine instance."""
        return self._state_for(machine).last_weight

    def last_branch(self, machine: "StateChart") -> "int | None":
        """Index of the branch selected by the last draw of this machine instance."""
        return self._state_for(machine).last_index

    def _state_for(self, machine: "StateChart") -> _LotteryState:
        states: "dict[int, _LotteryState]" = machine.__dict__.setdefault(
            "_weighted_lottery_states", {}
        )
        key = id(self)
        state = states.get(key)
        if state is None:
            state = states[key] = _LotteryState(self.seed)
        return state

    def _match(
        self,
        machine: "StateChart",
        index: int,
        event_data: "EventData | None",
        args: tuple,
        kwargs: dict,
    ) -> bool:
        state = self._state_for(machine)
        if event_data is None:
            # Preview (e.g. ``enabled_events``): peek at the outcome without
            # consuming a draw from the instance sequence.
            saved = state.rng.getstate()
            try:
                selected = self._select(
                    machine, state, args, kwargs, record=False, roll_fn=state.rng.random
                )
            finally:
                state.rng.setstate(saved)
            return selected == index

        sequence = event_data.trigger_data.sequence
        if state.cached_sequence != sequence:
            state.cached_sequence = sequence
            state.cached_selection = self._select(
                machine, state, args, kwargs, record=True, roll_fn=lambda: self._roll(state)
            )
        return state.cached_selection == index

    def _roll(self, state: _LotteryState) -> float:
        """Draw the next number of the instance sequence.

        Indirection so tests and subclasses can control the sequence.
        """
        return state.rng.random()

    def _select(
        self,
        machine: "StateChart",
        state: _LotteryState,
        args: tuple,
        kwargs: dict,
        *,
        record: bool,
        roll_fn: Any,
    ) -> "int | None":
        eligible = [
            index
            for index, transition in enumerate(self._transitions)
            if self._is_processable(machine, transition, args, kwargs)
        ]
        if not eligible:
            return None
        total = sum(self._weights[index] for index in eligible)
        threshold = roll_fn() * total
        cumulative = list(accumulate(self._weights[index] for index in eligible))
        position = min(bisect_right(cumulative, threshold), len(eligible) - 1)
        selected = eligible[position]
        if record:
            state.draws += 1
            state.last_index = selected
            state.last_weight = self._weights[selected]
        return selected

    def _is_processable(
        self, machine: "StateChart", transition: "Transition", args: tuple, kwargs: dict
    ) -> bool:
        return self._guards_pass(machine, transition, args, kwargs) and (
            self._stays_in_common_region(transition)
        )

    def _guards_pass(
        self, machine: "StateChart", transition: "Transition", args: tuple, kwargs: dict
    ) -> bool:
        executor = machine._callbacks[transition.cond.key]
        override = {
            **kwargs,
            "machine": machine,
            "transition": transition,
            "state": transition.source,
            "source": transition.source,
            "target": transition.target,
        }
        for wrapper in executor:
            if getattr(wrapper.meta.func, "_weighted_lottery", None) is self:
                continue
            if wrapper._iscoro:
                raise InvalidDefinition(
                    "WeightedLottery cannot inspect async guards while checking "
                    "eligibility. Declare synchronous guards for "
                    "weighted_transitions(..., eligible_only=True)."
                )
            if not wrapper.call(*args, **override):
                return False
        return True

    def _stays_in_common_region(self, transition: "Transition") -> bool:
        scope = self._common_scope()
        if scope is None:
            return True
        for target in transition.targets:
            for landing in _eventless_landings(target):
                if landing is not scope and not landing.is_descendant(scope):
                    return False
        return True

    def _common_scope(self) -> "State | None":
        if self._scope is _UNSET:
            source = cast("State", self._source)
            self._scope = next(
                (ancestor for ancestor in source.ancestors() if ancestor.parallel), None
            )
        return cast("State | None", self._scope)


def _eventless_landings(state: "State") -> "list[State]":
    """States where the machine would rest after the first determined eventless exit.

    A determined exit is eventless and carries no guard, so it is fixed by the
    chart alone. Only the first hop is followed: whether a branch stays usable
    depends on where the item lands *next*, not on further transport.
    """
    for current in chain([state], state.ancestors()):
        for transition in current.transitions:
            if transition.initial or not transition.is_eventless:
                continue
            if any(spec.group == CallbackGroup.COND for spec in transition._specs):
                continue
            return transition.targets or [state]
    return [state]


def _make_lottery_cond(index: int, lottery: WeightedLottery):
    """Create the condition callable of one lottery branch.

    The condition delegates to the lottery, which evaluates eligibility once per
    trigger and answers consistently for every branch of the same event.
    """

    def lottery_cond(*args, machine, event_data=None, **kwargs) -> bool:
        return lottery._match(machine, index, event_data, args, kwargs)

    lottery_cond.__name__ = f"lottery#{index}"
    lottery_cond.__qualname__ = f"_lottery_cond_{index}_{id(lottery)}"
    lottery_cond._weighted_lottery = lottery  # type: ignore[attr-defined]
    return lottery_cond


class WeightedTransitionList(TransitionList):
    """A :ref:`TransitionList` carrying the :ref:`WeightedLottery` that coordinates
    its draws, so callers can inspect the per-instance draw statistics."""

    def __init__(self, lottery: WeightedLottery):
        super().__init__()
        self.lottery = lottery


def weighted_transitions(
    source: "State",
    *destinations: _WeightedDest,
    seed: "int | float | str | None" = None,
    eligible_only: bool = False,
    lottery: "WeightedLottery | None" = None,
) -> TransitionList:
    """Create a :ref:`TransitionList` where transitions are selected probabilistically
    based on weights.

    Takes a ``source`` state and one or more ``(target, weight)`` tuples. For simple
    cases a plain tuple is enough. When you need transition options (``cond``, ``on``,
    etc.), use the :func:`to` helper to pass them as keyword arguments::

        move = weighted_transitions(
            standing,
            (walk, 70),                                  # plain tuple
            to(run, 30, cond="has_energy", on="sprint"), # with kwargs
            seed=42,
        )

    The returned :ref:`TransitionList` can be assigned to a class attribute just like
    any other event definition. At runtime, the engine evaluates the weighted conditions
    and selects exactly one transition per event dispatch according to the weight
    distribution.

    With ``eligible_only=True`` (or by passing a ``lottery``), the selection runs in
    the eligibility-aware mode coordinated by a :ref:`WeightedLottery`:

    - A draw is consumed **only** when the event actually fires and at least one
      branch is processable. Previews (``enabled_events``) and "cannot process"
      reports never consume a draw.
    - The weights are renormalized over the processable branches: a branch whose
      guards fail, or whose targets leave the common (parallel) region through a
      determined eventless exit, is skipped instead of wasting the draw.
    - Each state machine instance owns an independent random sequence.

    Args:
        source: The source state for all transitions.
        *destinations: ``(target, weight)`` tuples or :func:`to` calls. ``target`` may
            be a list/tuple of states for a multi-target branch (e.g. one branch
            entering states of several parallel regions).
        seed: Optional seed for the random number generator (for reproducibility).
        eligible_only: Enable the eligibility-aware mode with an internal lottery.
        lottery: An explicit :ref:`WeightedLottery` coordinating the draws. Implies
            ``eligible_only=True`` and gives access to per-instance draw statistics
            (``draws()``, ``last_weight()``, ``last_branch()``).

    Returns:
        A :ref:`TransitionList` combining all transitions with weighted conditions.
        In the eligibility-aware mode it is a :ref:`WeightedTransitionList` carrying
        the coordinating lottery as ``.lottery``.

    """
    from statemachine.state import State

    if not isinstance(source, State):
        raise TypeError(f"First argument must be a source State, got {type(source).__name__}")

    if not destinations:
        raise ValueError(
            "weighted_transitions() requires at least one (target, weight) destination"
        )

    if lottery is not None:
        if seed is not None:
            raise ValueError("Pass either 'seed' or 'lottery', not both")
        if not isinstance(lottery, WeightedLottery):
            raise TypeError(f"'lottery' must be a WeightedLottery, got {type(lottery).__name__}")
        eligible_only = True

    validated = [_validate_dest(i, item) for i, item in enumerate(destinations)]

    if not eligible_only:
        return _build_classic(source, validated, seed)

    lottery = lottery if lottery is not None else WeightedLottery(seed=seed)
    return _build_lottery(source, validated, lottery)


def _build_classic(
    source: "State", validated: "list[tuple[State | list[State], float, dict[str, Any]]]", seed
) -> TransitionList:
    """Build the default weighted transitions: the dice roll happens inside the
    conditions, shared by all instances of the state machine class."""
    weights = [w for _, w, _ in validated]
    total_weight = sum(weights)
    group = _WeightedGroup(weights, seed=seed)

    result = TransitionList()
    for index, (target, weight, kwargs) in enumerate(validated):
        trans = source.to(target, **kwargs)
        cond_fn = _make_weighted_cond(index, group, weight, total_weight)
        for transition in trans.transitions:
            transition.cond.add(cond_fn, priority=CallbackPriority.GENERIC, expected_value=True)
        result.add_transitions(trans)

    return result


def _build_lottery(
    source: "State",
    validated: "list[tuple[State | list[State], float, dict[str, Any]]]",
    lottery: "WeightedLottery",
) -> TransitionList:
    """Build eligibility-aware weighted transitions coordinated by ``lottery``."""
    transitions: "list[Transition]" = []
    result = WeightedTransitionList(lottery)
    for index, (target, _weight, kwargs) in enumerate(validated):
        trans = source.to(target, **kwargs)
        cond_fn = _make_lottery_cond(index, lottery)
        for transition in trans.transitions:
            transition.cond.add(cond_fn, priority=CallbackPriority.GENERIC, expected_value=True)
            transitions.append(transition)
        result.add_transitions(trans)
    lottery._bind(source, [w for _, w, _ in validated], transitions)

    return result
