"""Immutable data model for the offline handover.

The model deliberately mirrors the R serialization concepts instead of
flattening them: environments keep their identity, local keys and parent
edges, closures keep a reference to the environment they captured, and a
binding always points at the original value rather than a copy.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any

# A droppable binding is addressed by the environment id and its local
# key. The same key in different environments stays distinct.
BindingId = tuple[str, str]


class _Undefined:
    """Marker for a name that cannot be found on the parent chain."""

    _instance: _Undefined | None = None

    def __new__(cls) -> _Undefined:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNDEFINED"

    def __bool__(self) -> bool:
        return False


UNDEFINED = _Undefined()


class _Null:
    """Marker for R's NULL, which is distinct from an absent binding."""

    _instance: _Null | None = None

    def __new__(cls) -> _Null:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "NULL"


NULL = _Null()


@dataclass(frozen=True)
class EnvRef:
    """A value that is a reference to a shared environment."""

    env_id: str


@dataclass(frozen=True)
class ClosureRef:
    """A value that is a reference to a shared closure."""

    closure_id: str


# Values that may travel inside a binding or a ticket action.
RValue = (
    int
    | float
    | bool
    | str
    | _Null
    | EnvRef
    | ClosureRef
)

# Outcome of evaluating an expression: either a value or undefined.
EvalResult = RValue | _Undefined


@dataclass(frozen=True)
class Expr:
    """Base class of the supported expression subset."""


@dataclass(frozen=True)
class Lit(Expr):
    """A scalar literal or NULL."""

    value: RValue


@dataclass(frozen=True)
class Name(Expr):
    """A name lookup, resolved through the environment chain."""

    symbol: str


@dataclass(frozen=True)
class If(Expr):
    """Scalar conditional, with an optional else branch."""

    condition: Expr
    when_true: Expr
    when_false: Expr | None


@dataclass(frozen=True)
class Add(Expr):
    """Scalar addition."""

    left: Expr
    right: Expr


@dataclass(frozen=True)
class Eq(Expr):
    """Scalar equality."""

    left: Expr
    right: Expr


@dataclass(frozen=True)
class IsNull(Expr):
    """R's is.null, which only answers TRUE for an actual NULL."""

    operand: Expr


@dataclass(frozen=True)
class Call(Expr):
    """A whitelisted closure call without arguments."""

    callee: Expr


@dataclass(frozen=True)
class ClosureNode:
    """An uncompiled closure and the environment it actually captured."""

    closure_id: str
    env_id: str
    body: Expr
    name: str | None = None


@dataclass(frozen=True)
class Binding:
    """A local binding of an environment.

    Bindings are never duplicated: ``value`` is either a scalar or a
    reference to one of the shared environments or closures.
    """

    env_id: str
    key: str
    value: RValue
    ordinal: int
    droppable: bool = True

    @property
    def binding_id(self) -> BindingId:
        """Return the canonical identity of the binding."""
        return (self.env_id, self.key)


@dataclass
class EnvNode:
    """An environment with local keys and a single parent edge."""

    env_id: str
    parent_id: str | None
    bindings: dict[str, Binding] = field(default_factory=dict)
    is_base: bool = False
    is_empty: bool = False


class ActionKind(enum.Enum):
    """Kinds of mutations a review ticket may apply locally."""

    SET = "set"
    DELETE = "delete"
    REPARENT = "reparent"


@dataclass(frozen=True)
class Action:
    """One ticket mutation, addressed by the original environment id."""

    kind: ActionKind
    env_id: str
    key: str | None = None
    value: RValue | None = None
    new_parent_id: str | None = None

    @classmethod
    def set_value(
        cls,
        env_id: str,
        key: str,
        value: RValue,
    ) -> Action:
        """Build a local set action."""
        return cls(ActionKind.SET, env_id, key=key, value=value)

    @classmethod
    def delete_key(cls, env_id: str, key: str) -> Action:
        """Build a local delete action."""
        return cls(ActionKind.DELETE, env_id, key=key)

    @classmethod
    def reparent(cls, env_id: str, new_parent_id: str) -> Action:
        """Build a parent-edge replacement action."""
        return cls(
            ActionKind.REPARENT,
            env_id,
            new_parent_id=new_parent_id,
        )


@dataclass(frozen=True)
class ReadPort:
    """Requirement that a query genuinely read an environment and key."""

    query_index: int
    env_id: str
    key: str


@dataclass(frozen=True)
class Ticket:
    """A review ticket: actions first, then indicator queries."""

    ticket_id: str
    actions: tuple[Action, ...]
    queries: tuple[Expr, ...]
    read_ports: tuple[ReadPort, ...] = ()
    closure_id: str | None = None


@dataclass(frozen=True)
class LookupStep:
    """One resolution observed while evaluating a query."""

    symbol: str
    env_id: str
    key: str
    found: bool


@dataclass(frozen=True)
class QueryReplay:
    """The baseline and pruned result of one query."""

    query_index: int
    baseline: EvalResult
    replay: EvalResult
    matches: bool
    trace: tuple[LookupStep, ...]
    read_ports_ok: bool


@dataclass(frozen=True)
class TicketReplay:
    """Replay of every query in a ticket."""

    ticket_id: str
    queries: tuple[QueryReplay, ...]

    @property
    def accepted(self) -> bool:
        """Whether every query and read port matched the baseline."""
        return all(
            query.matches and query.read_ports_ok for query in self.queries
        )


@dataclass(frozen=True)
class AblationRecord:
    """Proof that one paid binding is necessary in the retention set."""

    binding: BindingId
    failed_ticket_id: str
    replay: TicketReplay


@dataclass(frozen=True)
class HandoverResult:
    """The chosen retention set and all replay evidence."""

    retained: tuple[BindingId, ...]
    cost: int
    replays: tuple[TicketReplay, ...]
    ablations: tuple[AblationRecord, ...]
    archive: Any

    @property
    def accepted(self) -> bool:
        """Whether every ticket is signed off against the baseline."""
        return all(replay.accepted for replay in self.replays)
