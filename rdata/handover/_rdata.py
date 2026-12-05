"""Ingest a parsed rdata object graph into a handover archive.

The parser already preserves R serialization references: environment and
closure definitions are canonical :class:`RObject` instances and later
uses appear as ``REF`` objects pointing back at them. This adapter keys
every environment and closure on that canonical object identity, so a
shared environment is never copied for another indicator.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..parser._parser import (
    EnvironmentValue,
    RData,
    RObject,
    RObjectType,
    parse_file,
)
from ._archive import (
    HandoverArchive,
    HandoverError,
    decode_action,
    decode_expr,
)
from ._model import (
    Add,
    Binding,
    BindingId,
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

_BASEENV_ID = "baseenv"
_EMPTYENV_ID = "emptyenv"
_GLOBALENV_ID = "globalenv"

_SPECIAL_ENVS = {
    RObjectType.BASEENV: _BASEENV_ID,
    RObjectType.EMPTYENV: _EMPTYENV_ID,
    RObjectType.GLOBALENV: _GLOBALENV_ID,
}

PairLike = RObject | None


def _resolve(obj: RObject) -> RObject:
    while obj.info.type is RObjectType.REF:
        assert obj.referenced_object is not None
        obj = obj.referenced_object
    return obj


def _symbol_name(symbol: RObject) -> str:
    symbol = _resolve(symbol)
    if symbol.info.type is not RObjectType.SYM:
        msg = f"Expected a symbol, got {symbol.info.type}"
        raise HandoverError(msg)
    char = _resolve(symbol.value)
    assert isinstance(char.value, bytes)
    return char.value.decode("utf-8")


def _pairlist_items(head: PairLike) -> list[tuple[str | None, RObject]]:
    items: list[tuple[str | None, RObject]] = []
    current = head
    while current is not None:
        current = _resolve(current)
        if current.info.type in {RObjectType.NIL, RObjectType.NILVALUE}:
            break
        if current.info.type is not RObjectType.LIST:
            msg = f"Expected a pairlist node, got {current.info.type}"
            raise HandoverError(msg)
        car, cdr = current.value
        key = None if current.tag is None else _symbol_name(current.tag)
        items.append((key, car))
        current = cdr
    return items


class _RDataAdapter:
    """Builds identity-stable archive nodes from a parsed R object."""

    def __init__(
        self,
        root: RObject,
        *,
        droppable_override: Mapping[BindingId, bool] | None,
    ) -> None:
        self.root = root
        self.droppable_override = droppable_override or {}
        self.env_ids: dict[int, str] = {}
        self.closure_ids: dict[int, str] = {}
        self.special_referenced: set[str] = set()
        self.visited_objects: set[int] = set()
        self.environments: list[EnvNode] = []
        self.closures: list[ClosureNode] = []
        self.closure_names: dict[str, str] = {}

    def build(self) -> tuple[list[EnvNode], list[ClosureNode]]:
        self._visit(self.root)
        if _EMPTYENV_ID in self.special_referenced:
            self.environments.append(
                EnvNode(
                    env_id=_EMPTYENV_ID,
                    parent_id=None,
                    is_empty=True,
                )
            )
        if _BASEENV_ID in self.special_referenced:
            self.environments.append(
                EnvNode(
                    env_id=_BASEENV_ID,
                    parent_id=_EMPTYENV_ID,
                    is_base=True,
                )
            )
        if _GLOBALENV_ID in self.special_referenced:
            self.environments.append(
                EnvNode(env_id=_GLOBALENV_ID, parent_id=_BASEENV_ID)
            )
        return self.environments, self.closures

    def _env_id_for(self, obj: RObject) -> str:
        canonical = _resolve(obj)
        special = _SPECIAL_ENVS.get(canonical.info.type)
        if special is not None:
            self.special_referenced.add(special)
            return special

        key = id(canonical)
        env_id = self.env_ids.get(key)
        if env_id is None:
            env_id = f"E{len(self.env_ids)}"
            self.env_ids[key] = env_id
        return env_id

    def _closure_id_for(self, obj: RObject) -> str:
        canonical = _resolve(obj)
        key = id(canonical)
        closure_id = self.closure_ids.get(key)
        if closure_id is None:
            closure_id = f"F{len(self.closure_ids)}"
            self.closure_ids[key] = closure_id
        return closure_id

    def _visit(self, obj: RObject) -> None:
        obj = _resolve(obj)
        obj_type = obj.info.type
        if obj_type in _SPECIAL_ENVS:
            self._env_id_for(obj)
            return

        identity = id(obj)
        if identity in self.visited_objects:
            return
        self.visited_objects.add(identity)

        if obj_type is RObjectType.ENV:
            self._visit_environment(obj)
        elif obj_type is RObjectType.CLO:
            self._visit_closure(obj)
        elif obj_type in {RObjectType.LIST, RObjectType.LANG}:
            if obj.tag is not None:
                self._visit(obj.tag)
            car, cdr = obj.value
            self._visit(car)
            self._visit(cdr)
        elif obj_type in {RObjectType.VEC, RObjectType.EXPR}:
            for element in obj.value:
                self._visit(element)
        elif obj_type is RObjectType.SYM:
            self._visit(obj.value)
        if obj.attributes is not None:
            self._visit(obj.attributes)

    def _visit_environment(self, obj: RObject) -> None:
        env_id = self._env_id_for(obj)
        value: EnvironmentValue = obj.value
        parent_id = (
            None
            if value.enclosure.info.type
            in {RObjectType.NIL, RObjectType.NILVALUE}
            else self._env_id_for(value.enclosure)
        )
        node = EnvNode(env_id=env_id, parent_id=parent_id)
        self.environments.append(node)

        ordinal = 0
        for source in (value.frame, *self._hash_tables(value.hash_table)):
            for key, car in _pairlist_items(source):
                if key is None or key in node.bindings:
                    continue
                car = _resolve(car)
                if car.info.type is RObjectType.CLO:
                    closure_id = self._closure_id_for(car)
                    self.closure_names.setdefault(closure_id, key)
                binding_id = (env_id, key)
                node.bindings[key] = Binding(
                    env_id=env_id,
                    key=key,
                    value=self._decode_value(car),
                    ordinal=ordinal,
                    droppable=self._is_droppable(binding_id),
                )
                ordinal += 1
                self._visit(car)

        self._visit(value.enclosure)
        self._visit(value.frame)
        self._visit(value.hash_table)

    def _hash_tables(self, hash_table: RObject) -> list[RObject]:
        hash_table = _resolve(hash_table)
        if hash_table.info.type in {RObjectType.NIL, RObjectType.NILVALUE}:
            return []
        if hash_table.info.type is not RObjectType.VEC:
            msg = f"Unexpected hash table type {hash_table.info.type}"
            raise HandoverError(msg)
        return list(hash_table.value)

    def _is_droppable(self, binding_id: BindingId) -> bool:
        override = self.droppable_override.get(binding_id)
        if override is not None:
            return override
        env_id, _ = binding_id
        return env_id not in {
            _BASEENV_ID,
            _EMPTYENV_ID,
            _GLOBALENV_ID,
        }

    def _visit_closure(self, obj: RObject) -> None:
        closure_id = self._closure_id_for(obj)
        assert obj.tag is not None
        env_id = self._env_id_for(obj.tag)
        formals, body = obj.value
        self.closures.append(
            ClosureNode(
                closure_id=closure_id,
                env_id=env_id,
                body=self._decode_expr(body),
                name=self.closure_names.get(closure_id),
            )
        )
        self._visit(obj.tag)
        self._visit(formals)
        self._visit(body)

    def _decode_value(self, obj: RObject) -> RValue:  # noqa: C901, PLR0911
        obj = _resolve(obj)
        obj_type = obj.info.type

        if obj_type in {RObjectType.NIL, RObjectType.NILVALUE}:
            return NULL
        if obj_type is RObjectType.ENV:
            return EnvRef(self._env_id_for(obj))
        if obj_type is RObjectType.CLO:
            return ClosureRef(self._closure_id_for(obj))
        if obj_type is RObjectType.INT:
            if obj.value.size != 1:
                msg = "Only scalar integer bindings are supported"
                raise HandoverError(msg)
            return int(obj.value[0])
        if obj_type is RObjectType.REAL:
            if obj.value.size != 1:
                msg = "Only scalar numeric bindings are supported"
                raise HandoverError(msg)
            return float(obj.value[0])
        if obj_type is RObjectType.LGL:
            if obj.value.size != 1:
                msg = "Only scalar logical bindings are supported"
                raise HandoverError(msg)
            return bool(obj.value[0])
        if obj_type is RObjectType.STR:
            if len(obj.value) != 1:
                msg = "Only scalar string bindings are supported"
                raise HandoverError(msg)
            char = _resolve(obj.value[0])
            assert isinstance(char.value, bytes)
            return char.value.decode("utf-8")

        msg = f"Binding value type {obj_type} is outside the supported subset"
        raise HandoverError(msg)

    def _decode_expr(self, obj: RObject) -> Expr:  # noqa: C901, PLR0912
        obj = _resolve(obj)
        obj_type = obj.info.type

        if obj_type is RObjectType.SYM:
            return Name(_symbol_name(obj))
        if obj_type in {
            RObjectType.INT,
            RObjectType.REAL,
            RObjectType.LGL,
            RObjectType.STR,
            RObjectType.NIL,
            RObjectType.NILVALUE,
        }:
            return Lit(self._decode_value(obj))
        if obj_type is not RObjectType.LANG:
            msg = f"Closure body node {obj_type} is outside the subset"
            raise HandoverError(msg)

        head, arg_pair = obj.value
        head = _resolve(head)
        args = [car for _key, car in _pairlist_items(arg_pair)]

        if head.info.type is RObjectType.SYM:
            operator = _symbol_name(head)
            if operator == "(":
                if len(args) != 1:
                    msg = "parenthesized expression takes one operand"
                    raise HandoverError(msg)
                return self._decode_expr(args[0])
            if operator == "if":
                if len(args) not in {2, 3}:
                    msg = "if needs a condition and one or two branches"
                    raise HandoverError(msg)
                when_false = (
                    None if len(args) == 2 else self._decode_expr(args[2])
                )
                return If(
                    condition=self._decode_expr(args[0]),
                    when_true=self._decode_expr(args[1]),
                    when_false=when_false,
                )
            if operator == "+":
                self._require_arity(operator, args, 2)
                return Add(
                    left=self._decode_expr(args[0]),
                    right=self._decode_expr(args[1]),
                )
            if operator == "==":
                self._require_arity(operator, args, 2)
                return Eq(
                    left=self._decode_expr(args[0]),
                    right=self._decode_expr(args[1]),
                )
            if operator == "is.null":
                self._require_arity(operator, args, 1)
                return IsNull(operand=self._decode_expr(args[0]))

        if args:
            msg = "Only zero-argument whitelisted closure calls are supported"
            raise HandoverError(msg)
        return Call(callee=self._decode_expr(head))

    @staticmethod
    def _require_arity(
        operator: str,
        args: Sequence[RObject],
        arity: int,
    ) -> None:
        if len(args) != arity:
            msg = f"{operator} expects {arity} arguments, got {len(args)}"
            raise HandoverError(msg)


def _decode_tickets(
    raw_tickets: Sequence[Mapping[str, Any]],
) -> list[Ticket]:
    tickets: list[Ticket] = []
    for raw in raw_tickets:
        read_ports = tuple(
            ReadPort(
                query_index=int(port["query"]),
                env_id=str(port["env"]),
                key=str(port["key"]),
            )
            for port in raw.get("read_ports", ())
        )
        closure = raw.get("closure")
        tickets.append(
            Ticket(
                ticket_id=str(raw["id"]),
                actions=tuple(
                    decode_action(action)
                    for action in raw.get("actions", ())
                ),
                queries=tuple(
                    decode_expr(query)
                    for query in raw.get("queries", ())
                ),
                read_ports=read_ports,
                closure_id=None if closure is None else str(closure),
            )
        )
    return tickets


def archive_from_rdata(
    source: str | Path | RData | RObject,
    *,
    tickets: Sequence[Mapping[str, Any]] | Sequence[Ticket] = (),
    droppable: Mapping[BindingId, bool] | None = None,
    whitelist: frozenset[str] | None = None,
) -> HandoverArchive:
    """Build a handover archive from a serialized or parsed rdata object.

    Args:
        source: Path to an ``.rds``/``.rda`` file, an already parsed
            :class:`RData`, or a root :class:`RObject`.
        tickets: Review tickets as JSON-compatible mappings or decoded
            :class:`Ticket` instances. Every ticket starts from the same
            post-handover state and names environments by their archive
            ids.
        droppable: Explicit per-binding pruning flags, keyed by
            ``(environment id, local key)``. Bindings of the base, empty
            and global environments are public and never priced.
        whitelist: Closure ids allowed as zero-argument calls. Defaults
            to every closure discovered in the file.

    Returns:
        An identity-preserving :class:`HandoverArchive`.
    """
    if isinstance(source, RData):
        root = source.object
    elif isinstance(source, RObject):
        root = source
    else:
        root = parse_file(source).object

    adapter = _RDataAdapter(root, droppable_override=droppable)
    environments, closures = adapter.build()

    decoded_tickets = (
        list(tickets)
        if tickets and all(isinstance(item, Ticket) for item in tickets)
        else _decode_tickets(tickets)  # type: ignore[arg-type]
    )

    return HandoverArchive(
        environments=environments,
        closures=closures,
        tickets=decoded_tickets,
        whitelist=whitelist,
    )
