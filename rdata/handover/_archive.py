"""The handover archive: environments, closures, bindings and tickets."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ._model import (
    Action,
    ActionKind,
    Add,
    Binding,
    Call,
    ClosureNode,
    ClosureRef,
    EnvNode,
    EnvRef,
    Eq,
    Expr,
    If,
    IsNull,
    Lit,
    Name,
    NULL,
    ReadPort,
    RValue,
    Ticket,
)


class HandoverError(ValueError):
    """Raised when an archive or ticket is outside the supported subset."""


def _decode_value(raw: Any) -> RValue:  # noqa: ANN401
    if raw is None:
        return NULL
    if isinstance(raw, bool | int | float | str):
        return raw
    if isinstance(raw, Mapping):
        if "@env" in raw:
            return EnvRef(str(raw["@env"]))
        if "@closure" in raw:
            return ClosureRef(str(raw["@closure"]))
    msg = f"Unsupported value in archive: {raw!r}"
    raise HandoverError(msg)


def decode_expr(raw: Any) -> Expr:  # noqa: ANN401, C901, PLR0912
    if not isinstance(raw, Mapping):
        msg = f"Expression must be a mapping, got {raw!r}"
        raise HandoverError(msg)

    kind = raw.get("expr")
    if kind == "lit":
        return Lit(_decode_value(raw.get("value")))
    if kind == "name":
        symbol = raw.get("symbol")
        if not isinstance(symbol, str):
            msg = f"Name needs a string symbol, got {raw!r}"
            raise HandoverError(msg)
        return Name(symbol)
    if kind == "if":
        when_false = raw.get("false")
        return If(
            condition=decode_expr(raw["condition"]),
            when_true=decode_expr(raw["true"]),
            when_false=(
                None
                if when_false is None
                else decode_expr(when_false)
            ),
        )
    if kind == "add":
        return Add(
            left=decode_expr(raw["left"]),
            right=decode_expr(raw["right"]),
        )
    if kind == "eq":
        return Eq(
            left=decode_expr(raw["left"]),
            right=decode_expr(raw["right"]),
        )
    if kind == "is_null":
        return IsNull(operand=decode_expr(raw["operand"]))
    if kind == "call":
        return Call(callee=decode_expr(raw["callee"]))

    msg = f"Unsupported expression kind: {kind!r}"
    raise HandoverError(msg)


def decode_action(raw: Any) -> Action:  # noqa: ANN401
    if not isinstance(raw, Mapping):
        msg = f"Action must be a mapping, got {raw!r}"
        raise HandoverError(msg)

    kind = raw.get("action")
    env_id = str(raw["env"])
    if kind == ActionKind.SET.value:
        return Action.set_value(
            env_id,
            str(raw["key"]),
            _decode_value(raw.get("value")),
        )
    if kind == ActionKind.DELETE.value:
        return Action.delete_key(env_id, str(raw["key"]))
    if kind == ActionKind.REPARENT.value:
        parent = raw.get("parent")
        return Action.reparent(
            env_id,
            None if parent is None else str(parent),
        )

    msg = f"Unsupported action kind: {kind!r}"
    raise HandoverError(msg)


class HandoverArchive:
    """Shared, identity-preserving view of everything found in the archive.

    Environments are never merged into a flat dictionary: each one keeps
    its own local keys and parent edge. Bindings are addressed by their
    original position ``(environment id, local key)`` and the values are
    shared references, not copies.
    """

    def __init__(
        self,
        environments: Sequence[EnvNode],
        closures: Sequence[ClosureNode],
        tickets: Sequence[Ticket],
        *,
        whitelist: frozenset[str] | None = None,
    ) -> None:
        self.environments: dict[str, EnvNode] = {
            env.env_id: env for env in environments
        }
        self.closures: dict[str, ClosureNode] = {
            closure.closure_id: closure for closure in closures
        }
        self.tickets: tuple[Ticket, ...] = tuple(tickets)
        self.whitelist: frozenset[str] = (
            frozenset(self.closures) if whitelist is None else whitelist
        )
        self._droppable_order: tuple[Binding, ...] = self._index_bindings()
        self._validate()

    def _index_bindings(self) -> tuple[Binding, ...]:
        ordered: list[Binding] = []
        for env in self.environments.values():
            for binding in env.bindings.values():
                if binding.droppable:
                    ordered.append(binding)
        return tuple(ordered)

    def _validate(self) -> None:
        for env in self.environments.values():
            if (
                env.parent_id is not None
                and env.parent_id not in self.environments
            ):
                msg = (
                    f"Environment {env.env_id!r} points at unknown parent "
                    f"{env.parent_id!r}"
                )
                raise HandoverError(msg)
            for binding in env.bindings.values():
                self._validate_value(binding.value)

        for closure in self.closures.values():
            if closure.env_id not in self.environments:
                msg = (
                    f"Closure {closure.closure_id!r} captured unknown "
                    f"environment {closure.env_id!r}"
                )
                raise HandoverError(msg)
            if closure.closure_id not in self.whitelist:
                msg = (
                    f"Closure {closure.closure_id!r} is not on the call "
                    "whitelist"
                )
                raise HandoverError(msg)

        for ticket in self.tickets:
            for action in ticket.actions:
                if action.env_id not in self.environments:
                    msg = (
                        f"Ticket {ticket.ticket_id!r} mutates unknown "
                        f"environment {action.env_id!r}"
                    )
                    raise HandoverError(msg)
                if (
                    action.kind is ActionKind.REPARENT
                    and action.new_parent_id is not None
                    and action.new_parent_id not in self.environments
                ):
                    msg = (
                        f"Ticket {ticket.ticket_id!r} reparents to unknown "
                        f"environment {action.new_parent_id!r}"
                    )
                    raise HandoverError(msg)
            for port in ticket.read_ports:
                if port.query_index >= len(ticket.queries):
                    msg = (
                        f"Read port of ticket {ticket.ticket_id!r} addresses "
                        f"query {port.query_index}, but the ticket has "
                        f"{len(ticket.queries)} queries"
                    )
                    raise HandoverError(msg)
                if port.env_id not in self.environments:
                    msg = (
                        f"Read port of ticket {ticket.ticket_id!r} addresses "
                        f"unknown environment {port.env_id!r}"
                    )
                    raise HandoverError(msg)

        self._assert_acyclic()

    def _validate_value(self, value: RValue) -> None:
        if isinstance(value, EnvRef) and value.env_id not in self.environments:
            msg = f"Binding references unknown environment {value.env_id!r}"
            raise HandoverError(msg)
        if (
            isinstance(value, ClosureRef)
            and value.closure_id not in self.closures
        ):
            msg = f"Binding references unknown closure {value.closure_id!r}"
            raise HandoverError(msg)

    def _assert_acyclic(self) -> None:
        for env in self.environments.values():
            seen: set[str] = set()
            current: EnvNode | None = env
            while current is not None:
                if current.env_id in seen:
                    msg = (
                        "Environment parent chain contains a cycle at "
                        f"{current.env_id!r}"
                    )
                    raise HandoverError(msg)
                seen.add(current.env_id)
                current = (
                    None
                    if current.parent_id is None
                    else self.environments[current.parent_id]
                )

    @property
    def droppable_bindings(self) -> tuple[Binding, ...]:
        """All droppable bindings in global input order."""
        return self._droppable_order

    def all_droppable_ids(self) -> frozenset[tuple[str, str]]:
        """Return the identity of every binding that may be pruned."""
        return frozenset(
            binding.binding_id for binding in self._droppable_order
        )

    def baseline_retention(self) -> frozenset[tuple[str, str]]:
        """Retention set reproducing the unpruned archive."""
        return self.all_droppable_ids()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> HandoverArchive:
        """Build an archive from a plain JSON-compatible mapping."""
        environments: list[EnvNode] = []
        for env_raw in data.get("environments", ()):
            env_id = str(env_raw["id"])
            env = EnvNode(
                env_id=env_id,
                parent_id=(
                    None
                    if env_raw.get("parent") is None
                    else str(env_raw["parent"])
                ),
                is_base=bool(env_raw.get("base", False)),
                is_empty=bool(env_raw.get("empty", False)),
            )
            for ordinal, binding_raw in enumerate(env_raw.get("bindings", ())):
                key = str(binding_raw["key"])
                binding = Binding(
                    env_id=env_id,
                    key=key,
                    value=_decode_value(binding_raw.get("value")),
                    ordinal=ordinal,
                    droppable=bool(binding_raw.get("droppable", True)),
                )
                env.bindings[key] = binding
            environments.append(env)

        closures = [
            ClosureNode(
                closure_id=str(closure_raw["id"]),
                env_id=str(closure_raw["env"]),
                body=decode_expr(closure_raw["body"]),
                name=closure_raw.get("name"),
            )
            for closure_raw in data.get("closures", ())
        ]

        tickets: list[Ticket] = []
        for ticket_raw in data.get("tickets", ()):
            queries = tuple(
                decode_expr(query_raw)
                for query_raw in ticket_raw.get("queries", ())
            )
            read_ports = tuple(
                ReadPort(
                    query_index=int(port_raw["query"]),
                    env_id=str(port_raw["env"]),
                    key=str(port_raw["key"]),
                )
                for port_raw in ticket_raw.get("read_ports", ())
            )
            closure_raw = ticket_raw.get("closure")
            tickets.append(
                Ticket(
                    ticket_id=str(ticket_raw["id"]),
                    actions=tuple(
                        decode_action(action_raw)
                        for action_raw in ticket_raw.get("actions", ())
                    ),
                    queries=queries,
                    read_ports=read_ports,
                    closure_id=(
                        None if closure_raw is None else str(closure_raw)
                    ),
                )
            )

        whitelist_raw = data.get("whitelist")
        whitelist = (
            None
            if whitelist_raw is None
            else frozenset(str(item) for item in whitelist_raw)
        )

        return cls(environments, closures, tickets, whitelist=whitelist)


def load_archive(source: str | Path | Mapping[str, Any]) -> HandoverArchive:
    """Load an archive from a JSON path, JSON text or ready mapping."""
    if isinstance(source, Mapping):
        return HandoverArchive.from_mapping(source)

    path = Path(source)
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
    else:
        data = json.loads(str(source))
    return HandoverArchive.from_mapping(data)
