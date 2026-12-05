"""Replay engine for the supported, acyclic expression subset."""

from __future__ import annotations

from dataclasses import dataclass, field

from ._archive import HandoverArchive, HandoverError
from ._model import (
    Action,
    ActionKind,
    Add,
    Binding,
    BindingId,
    Call,
    ClosureRef,
    EnvRef,
    Eq,
    EvalResult,
    Expr,
    If,
    IsNull,
    Lit,
    LookupStep,
    Name,
    NULL,
    QueryReplay,
    RValue,
    Ticket,
    TicketReplay,
    UNDEFINED,
    _Null,
    _Undefined,
)


class _Deleted:
    """Marker used by ticket delete/set overrides on a local key."""

    _instance: _Deleted | None = None

    def __new__(cls) -> _Deleted:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance


DELETED = _Deleted()
Override = RValue | _Deleted


def values_equal(left: EvalResult, right: EvalResult) -> bool:
    """Compare evaluation outcomes, including NULL and undefined."""
    if isinstance(left, _Undefined) or isinstance(right, _Undefined):
        return isinstance(left, _Undefined) and isinstance(right, _Undefined)
    if isinstance(left, _Null) or isinstance(right, _Null):
        return isinstance(left, _Null) and isinstance(right, _Null)
    if isinstance(left, EnvRef) or isinstance(right, EnvRef):
        return (
            isinstance(left, EnvRef)
            and isinstance(right, EnvRef)
            and left.env_id == right.env_id
        )
    if isinstance(left, ClosureRef) or isinstance(right, ClosureRef):
        return (
            isinstance(left, ClosureRef)
            and isinstance(right, ClosureRef)
            and left.closure_id == right.closure_id
        )
    if isinstance(left, str) or isinstance(right, str):
        return (
            isinstance(left, str)
            and isinstance(right, str)
            and left == right
        )
    # R's == coerces logical values to 0/1 before comparing numbers.
    if isinstance(left, int | float) and isinstance(right, int | float):
        return left == right
    return False


@dataclass
class ReplayState:
    """Per-ticket mutable view over an immutable archive."""

    archive: HandoverArchive
    retained: frozenset[BindingId]
    overrides: dict[str, dict[str, Override]] = field(default_factory=dict)
    parent_overrides: dict[str, str | None] = field(default_factory=dict)
    trace: list[LookupStep] = field(default_factory=list)

    def effective_parent(self, env_id: str) -> str | None:
        """Return the parent edge after ticket reparenting."""
        if env_id in self.parent_overrides:
            return self.parent_overrides[env_id]
        return self.archive.environments[env_id].parent_id

    def apply(self, action: Action) -> None:
        """Apply one ticket action in ticket order."""
        if action.kind is ActionKind.REPARENT:
            self.parent_overrides[action.env_id] = action.new_parent_id
            return

        assert action.key is not None
        local = self.overrides.setdefault(action.env_id, {})
        if action.kind is ActionKind.DELETE:
            local[action.key] = DELETED
        else:
            assert action.value is not None
            local[action.key] = action.value

    def _resolve_local(
        self,
        env_id: str,
        key: str,
    ) -> tuple[bool, RValue | None]:
        override = self.overrides.get(env_id, {}).get(key)
        if override is not None:
            if isinstance(override, _Deleted):
                return False, None
            return True, override

        env = self.archive.environments[env_id]
        binding: Binding | None = env.bindings.get(key)
        if binding is None:
            return False, None
        if binding.droppable and binding.binding_id not in self.retained:
            return False, None
        return True, binding.value

    def lookup(self, symbol: str, start_env_id: str) -> EvalResult:
        """Resolve a name, honoring NULL bindings and pruning."""
        current_id: str | None = start_env_id
        while current_id is not None:
            found, value = self._resolve_local(current_id, symbol)
            self.trace.append(
                LookupStep(
                    symbol=symbol,
                    env_id=current_id,
                    key=symbol,
                    found=found,
                )
            )
            if found:
                assert value is not None
                return value
            current_id = self.effective_parent(current_id)
        return UNDEFINED


def _is_truthy(value: EvalResult) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    msg = f"Condition must be a scalar, got {value!r}"
    raise HandoverError(msg)


def evaluate(
    expr: Expr,
    start_env_id: str,
    state: ReplayState,
) -> EvalResult:
    """Evaluate one expression of the supported subset."""
    if isinstance(expr, Lit):
        return expr.value

    if isinstance(expr, Name):
        return state.lookup(expr.symbol, start_env_id)

    if isinstance(expr, If):
        condition = evaluate(expr.condition, start_env_id, state)
        if isinstance(condition, _Undefined):
            return UNDEFINED
        branch = (
            expr.when_true if _is_truthy(condition) else expr.when_false
        )
        if branch is None:
            return NULL
        return evaluate(branch, start_env_id, state)

    if isinstance(expr, Add):
        left = evaluate(expr.left, start_env_id, state)
        right = evaluate(expr.right, start_env_id, state)
        if isinstance(left, _Undefined) or isinstance(right, _Undefined):
            return UNDEFINED
        # Logical scalars take part in arithmetic as 0/1, as in R.
        if not isinstance(left, int | float) or not isinstance(
            right, int | float
        ):
            msg = (
                "Addition needs numeric or logical scalars, got "
                f"{left!r} and {right!r}"
            )
            raise HandoverError(msg)
        return left + right

    if isinstance(expr, Eq):
        left = evaluate(expr.left, start_env_id, state)
        right = evaluate(expr.right, start_env_id, state)
        if isinstance(left, _Undefined) or isinstance(right, _Undefined):
            return UNDEFINED
        return values_equal(left, right)

    if isinstance(expr, IsNull):
        operand = evaluate(expr.operand, start_env_id, state)
        if isinstance(operand, _Undefined):
            return UNDEFINED
        return isinstance(operand, _Null)

    if isinstance(expr, Call):
        callee = evaluate(expr.callee, start_env_id, state)
        if isinstance(callee, _Undefined):
            return UNDEFINED
        if not isinstance(callee, ClosureRef):
            msg = f"Whitelisted call needs a closure, got {callee!r}"
            raise HandoverError(msg)
        closure = state.archive.closures.get(callee.closure_id)
        if (
            closure is None
            or closure.closure_id not in state.archive.whitelist
        ):
            msg = f"Closure {callee.closure_id!r} is not callable here"
            raise HandoverError(msg)
        return evaluate(closure.body, closure.env_id, state)

    msg = f"Unsupported expression: {expr!r}"
    raise HandoverError(msg)


def _ports_satisfied(
    ticket: Ticket,
    query_index: int,
    trace: tuple[LookupStep, ...],
) -> bool:
    expected = [
        port
        for port in ticket.read_ports
        if port.query_index == query_index
    ]
    for port in expected:
        if not any(
            step.found
            and step.env_id == port.env_id
            and step.key == port.key
            for step in trace
        ):
            return False
    return True


def simulate_ticket(
    archive: HandoverArchive,
    ticket: Ticket,
    retained: frozenset[BindingId],
) -> list[tuple[EvalResult, tuple[LookupStep, ...]]]:
    """Run a ticket's actions and queries under one retention set."""
    if ticket.closure_id is None:
        msg = f"Ticket {ticket.ticket_id!r} needs a closure entry point"
        raise HandoverError(msg)
    closure = archive.closures.get(ticket.closure_id)
    if closure is None:
        msg = (
            f"Ticket {ticket.ticket_id!r} references unknown closure "
            f"{ticket.closure_id!r}"
        )
        raise HandoverError(msg)

    state = ReplayState(archive=archive, retained=retained)
    for action in ticket.actions:
        state.apply(action)
    outcomes: list[tuple[EvalResult, tuple[LookupStep, ...]]] = []
    for query in ticket.queries:
        state.trace = []
        result = evaluate(query, closure.env_id, state)
        outcomes.append((result, tuple(state.trace)))
    return outcomes


def replay_ticket(
    archive: HandoverArchive,
    ticket: Ticket,
    retained: frozenset[BindingId],
    baseline: (
        list[tuple[EvalResult, tuple[LookupStep, ...]]] | None
    ) = None,
) -> TicketReplay:
    """Replay one ticket under a retention set and against the baseline."""
    baseline_runs = (
        simulate_ticket(archive, ticket, archive.baseline_retention())
        if baseline is None
        else baseline
    )
    replay_runs = simulate_ticket(archive, ticket, retained)

    query_replays: list[QueryReplay] = []
    for index, (
        (base_result, _base_trace),
        (outcome, trace),
    ) in enumerate(zip(baseline_runs, replay_runs, strict=True)):
        query_replays.append(
            QueryReplay(
                query_index=index,
                baseline=base_result,
                replay=outcome,
                matches=values_equal(base_result, outcome),
                trace=trace,
                read_ports_ok=_ports_satisfied(ticket, index, trace),
            )
        )

    return TicketReplay(
        ticket_id=ticket.ticket_id,
        queries=tuple(query_replays),
    )


def replay_all(
    archive: HandoverArchive,
    retained: frozenset[BindingId],
) -> tuple[TicketReplay, ...]:
    """Replay every ticket and return the signed records."""
    return tuple(
        replay_ticket(archive, ticket, retained)
        for ticket in archive.tickets
    )


def accepted(
    archive: HandoverArchive,
    retained: frozenset[BindingId],
) -> bool:
    """Whether the retention set signs off every ticket."""
    return all(
        replay.accepted for replay in replay_all(archive, retained)
    )


def candidate_bindings(
    archive: HandoverArchive,
    replay: TicketReplay,
    chosen: frozenset[BindingId],
) -> tuple[Binding, ...]:
    """Droppable bindings that could still repair a failing ticket.

    Only bindings located at environment/key pairs actually visited by the
    failing queries can influence them; the shared parent environment is
    therefore decided once, not once per call site.
    """
    visited: set[BindingId] = set()
    for query in replay.queries:
        for step in query.trace:
            visited.add((step.env_id, step.key))

    return tuple(
        binding
        for binding in archive.droppable_bindings
        if binding.binding_id in visited
        and binding.binding_id not in chosen
    )
