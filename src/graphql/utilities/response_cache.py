"""Cache successful GraphQL read responses with explicit reuse boundaries.

This utility answers a practical question for data collection jobs that issue
the same GraphQL queries repeatedly: *which previously executed read may be
reused for an incoming request, and which must be fetched again?*

Deduplicating requests by query text alone is unsafe:

* The same query text can be run with different variable values, for example
  two regions. Each request must keep its own balance; results must never be
  shared across the two.
* A different report may legitimately ask for the same confirmed region and
  field with the same qualification. That independent read can be served from
  the cache, saving one backend call.
* A field or fragment skipped with ``@skip``/``@include`` is never executed.
  Its absence must not be mistaken for an empty (``null``) value that was
  actually read.
* The same field requested through different qualification scopes (different
  arguments) must be fetched independently even when the backend happens to
  return equal values.
* Expired entries cannot be served, while the audit trail of an old report
  must still reveal which cached entry it used at the time.

The cache therefore keys every *root Query field read* on an identity that
combines the parent type, the field, a frozen copy of its coerced arguments
(the qualification scope), its directives and its selection set. Only
successful reads are stored, entries carry an expiry time, and every request
keeps an auditable record of the planned scopes and the actual hits and
fetches.

The caching unit is intentionally limited to root ``Query`` fields. Nested
fields belong to different parent entities whose identity is not known here,
so they always pass through to the original resolver; the cached root value
already carries their data along with it. Mutations and subscriptions are
never cached because they have side effects or stream incremental results.
Documents using fragment variable definitions or ``@defer``/``@stream`` also
bypass the cache and are executed plainly, since their scopes cannot be
planned safely with the root-field identity used here.
"""

from __future__ import annotations

from contextvars import ContextVar
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import uuid4

from ..language import print_ast
from ..language.ast import (
    FieldNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    OperationDefinitionNode,
)
from ..pyutils import is_awaitable

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..execution.collect_fields import FragmentDetails
    from ..execution.execute import ExecutionResult
    from ..execution.values import VariableValues
    from ..language.ast import DocumentNode, SelectionSetNode
    from ..type.definition import GraphQLField, GraphQLObjectType, GraphQLSchema

__all__ = [
    "CachedExecutionResult",
    "CachedRead",
    "FieldScope",
    "ResponseCache",
]

# Holds the ReadStore for the request currently executing, so that resolver
# wrappers can find it without changing the user-supplied context value.
_current_store: ContextVar[ReadStore | None] = ContextVar(
    "graphql_response_cache_store", default=None
)


class FieldScope(NamedTuple):
    """A planned root field read and whether it is actually executed.

    :param response_key: Key under which the field appears in the response.
    :param parent_type: Name of the object type owning the field.
    :param field_name: Name of the field as declared in the schema.
    :param qualifier: Frozen, hashable coerced arguments (qualification scope).
    :param identity: Full cache identity used for this read.
    :param included: Whether the field is executed for this request. A field
        skipped through ``@skip``/``@include`` or a non-matching fragment
        condition is recorded with ``False`` and must never be treated as
        fetched empty data.
    """

    response_key: str
    """Key under which the field appears in the response."""
    parent_type: str
    """Name of the object type owning the field."""
    field_name: str
    """Name of the field as declared in the schema."""
    qualifier: tuple
    """Frozen, hashable coerced arguments (qualification scope)."""
    identity: tuple
    """Full cache identity used for this read."""
    included: bool
    """Whether the field is executed for this request.

    A field skipped through ``@skip``/``@include`` or a non-matching fragment
    condition is recorded with ``False`` and must never be treated as fetched
    empty data.
    """


class CachedRead(NamedTuple):
    """One recorded backend interaction during a cached request."""

    identity: tuple
    """Full cache identity of the read."""
    kind: str
    """``"fetch"`` for a fresh backend read or ``"hit"`` for a reused entry."""
    value: Any
    """Value returned by the backend or reused from the cache."""
    fetched_at: float
    """Clock time at which the value was originally fetched."""
    expires_at: float | None
    """Clock time after which the value must not be reused."""
    source_request_id: str
    """The request that produced the value (the current one on a fetch)."""


class CachedExecutionResult(NamedTuple):
    """The execution result together with its cache audit trail."""

    request_id: str
    """Unique identifier of this request, used to reopen its audit record."""
    result: ExecutionResult
    """The ordinary GraphQL execution result."""
    reads: list[CachedRead]
    """The backend fetches and cache hits performed for this request."""
    plan: list[FieldScope]
    """The root field scopes planned before execution."""
    boundaries: list[str]
    """Human-readable reuse boundary decisions for this request."""
    started_at: float
    """Clock time at which the request started."""

    @property
    def fetch_count(self) -> int:
        """Number of reads actually sent to the backend."""
        return sum(1 for read in self.reads if read.kind == "fetch")

    @property
    def hit_count(self) -> int:
        """Number of reads served from unexpired cache entries."""
        return sum(1 for read in self.reads if read.kind == "hit")

    @property
    def data(self) -> dict | None:
        """The displayed response data, identical to a plain execution."""
        return self.result.data


class CacheEntry(NamedTuple):
    """A stored successful read."""

    identity: tuple
    value: Any
    fetched_at: float
    expires_at: float
    request_id: str


class ReadStore:
    """Per-request bookkeeping connecting resolvers with the cache."""

    def __init__(self, cache: ResponseCache, request_id: str) -> None:
        self.cache = cache
        self.request_id = request_id
        self.reads: list[CachedRead] = []

    def get_or_fetch(
        self,
        identity: tuple,
        original: Callable,
        root: Any,
        info: Any,
        kwargs: dict[str, Any],
    ) -> Any:
        """Return a cached value when reusable, otherwise fetch and store."""
        now = self.cache.clock()
        entry = self.cache.get_entry(identity, now)
        if entry is not None:
            self.reads.append(
                CachedRead(
                    identity,
                    "hit",
                    entry.value,
                    entry.fetched_at,
                    entry.expires_at,
                    entry.request_id,
                )
            )
            return entry.value
        value = original(root, info, **kwargs)
        if is_awaitable(value):
            return self._await_and_store(identity, value)
        self._store(identity, value)
        return value

    async def _await_and_store(self, identity: tuple, awaitable: Any) -> Any:
        value = await awaitable
        self._store(identity, value)
        return value

    def _store(self, identity: tuple, value: Any) -> None:
        fetched_at = self.cache.clock()
        expires_at = fetched_at + self.cache.ttl_for(identity)
        self.cache.put_entry(
            CacheEntry(identity, value, fetched_at, expires_at, self.request_id)
        )
        self.reads.append(
            CachedRead(
                identity,
                "fetch",
                value,
                fetched_at,
                expires_at,
                self.request_id,
            )
        )


def _freeze(value: Any) -> Any:
    """Convert JSON-like argument values into hashable qualification scopes."""
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze(val)) for key, val in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _directive_signature(nodes: list[FieldNode]) -> tuple:
    parts = []
    for node in nodes:
        for directive in node.directives or ():
            arguments = tuple(
                sorted(print_ast(argument) for argument in directive.arguments or ())
            )
            parts.append((directive.name.value, arguments))
    return tuple(sorted(parts))


def _selection_signature(nodes: list[FieldNode]) -> tuple:
    return tuple(
        sorted(
            print_ast(node.selection_set)
            for node in nodes
            if node.selection_set is not None
        )
    )


def _field_identity(
    parent_type: str, field_name: str, qualifier: Any, nodes: list[FieldNode]
) -> tuple:
    return (
        parent_type,
        field_name,
        _freeze(qualifier),
        _directive_signature(nodes),
        _selection_signature(nodes),
    )


def _query_type(schema: GraphQLSchema) -> GraphQLObjectType:
    """Return the root Query type, which a query operation must have."""
    query_type = schema.query_type
    if query_type is None:
        msg = "Schema must define a query type to cache query operations."
        raise TypeError(msg)
    return query_type


class ResponseCache:
    """Cache successful root Query reads and record every reuse decision.

    The cache stores one entry per root-field identity (parent type, field,
    frozen arguments, directives and selection set), so identical query text
    run with different variables never shares a result, while two independent
    requests confirming the same scope can reuse one read.

    :param default_ttl: Time to live in seconds for entries without a custom
        TTL. Expired entries are never served.
    :param ttl: Optional callable returning the TTL for a given identity,
        allowing per-field freshness requirements.
    :param clock: Monotonic clock used for expiry decisions; injectable for
        deterministic tests.

    >>> from graphql import build_schema, ResponseCache
    >>> schema = build_schema("type Query { balance(region: String!): Int }")
    >>> class Root:
    ...     def __init__(self): self.calls = 0
    ...     def balance(self, _info, region):
    ...         self.calls += 1
    ...         return {"cn": 100, "us": 200}[region]
    >>> root = Root()
    >>> class Clock:
    ...     def __init__(self): self.time = 0.0
    ...     def __call__(self): return self.time
    ...     def advance(self, seconds): self.time += seconds
    >>> cache = ResponseCache(default_ttl=10, clock=Clock())
    >>> query = "query ($r: String!) { balance(region: $r) }"
    >>> first = cache.execute_sync(schema, query, {"r": "cn"}, root_value=root)
    >>> second = cache.execute_sync(schema, query, {"r": "cn"}, root_value=root)
    >>> (first.data, first.fetch_count, second.fetch_count, second.hit_count)
    ({'balance': 100}, 1, 0, 1)
    >>> root.calls
    1
    """

    def __init__(
        self,
        default_ttl: float = 300.0,
        ttl: Callable[[tuple], float] | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.default_ttl = default_ttl
        self._ttl = ttl
        self.clock = clock
        self._entries: dict[tuple, CacheEntry] = {}
        self.history: list[CachedExecutionResult] = []

    def ttl_for(self, identity: tuple) -> float:
        """Return the freshness window for an identity.

        :meta private:
        """
        if self._ttl is not None:
            return self._ttl(identity)
        return self.default_ttl

    def get_entry(self, identity: tuple, now: float) -> CacheEntry | None:
        """Return the unexpired entry for an identity, else None.

        :meta private:
        """
        entry = self._entries.get(identity)
        if entry is None or entry.expires_at <= now:
            # An expired old result must not be reused.
            return None
        return entry

    def put_entry(self, entry: CacheEntry) -> None:
        """Store or replace the entry for its identity.

        :meta private:
        """
        self._entries[entry.identity] = entry

    async def execute(
        self,
        schema: GraphQLSchema,
        query: str,
        variable_values: dict[str, Any] | None = None,
        operation_name: str | None = None,
        root_value: Any = None,
        context_value: Any = None,
    ) -> CachedExecutionResult:
        """Execute a query, reusing unexpired successful reads.

        Await this coroutine; it performs the same execution as
        :func:`graphql.execution.execute` but routes each root Query field
        through the cache and records the fetches and hits.

        :param schema: The GraphQL schema used for execution.
        :param query: The GraphQL query text to execute.
        :param variable_values: Runtime variables keyed by variable name.
        :param operation_name: Name of the operation to run, if several.
        :param root_value: Initial root value passed to root resolvers.
        :param context_value: Application context passed to every resolver.
        :returns: The execution result together with its audit trail.

        >>> import asyncio
        >>> from graphql import build_schema, ResponseCache
        >>> schema = build_schema("type Query { ping: String }")
        >>> class Root:
        ...     def ping(self, _info): return "pong"
        >>> cache = ResponseCache()
        >>> result = asyncio.run(cache.execute(schema, "{ ping }", root_value=Root()))
        >>> (result.data, result.fetch_count, result.hit_count)
        ({'ping': 'pong'}, 1, 0)
        """
        from ..execution.execute import execute

        result = self._run(
            execute,
            schema,
            query,
            variable_values,
            operation_name,
            root_value,
            context_value,
        )
        if is_awaitable(result):
            return await result
        return result

    def execute_sync(
        self,
        schema: GraphQLSchema,
        query: str,
        variable_values: dict[str, Any] | None = None,
        operation_name: str | None = None,
        root_value: Any = None,
        context_value: Any = None,
    ) -> CachedExecutionResult:
        """Execute a query synchronously, reusing unexpired successful reads.

        All resolvers must be synchronous, mirroring
        :func:`graphql.execution.execute_sync`.

        :param schema: The GraphQL schema used for execution.
        :param query: The GraphQL query text to execute.
        :param variable_values: Runtime variables keyed by variable name.
        :param operation_name: Name of the operation to run, if several.
        :param root_value: Initial root value passed to root resolvers.
        :param context_value: Application context passed to every resolver.
        :returns: The execution result together with its audit trail.

        >>> from graphql import build_schema, ResponseCache
        >>> schema = build_schema("type Query { ping: String }")
        >>> class Root:
        ...     def ping(self, _info): return "pong"
        >>> cache = ResponseCache()
        >>> result = cache.execute_sync(schema, "{ ping }", root_value=Root())
        >>> (result.data, result.fetch_count)
        ({'ping': 'pong'}, 1)
        """
        from ..execution.execute import execute_sync

        result = self._run(
            execute_sync,
            schema,
            query,
            variable_values,
            operation_name,
            root_value,
            context_value,
        )
        if is_awaitable(result):  # pragma: no cover - guarded by execute_sync
            msg = "Cached sync execution returned an awaitable."
            raise TypeError(msg)
        return result

    def _run(
        self,
        execute: Callable,
        schema: GraphQLSchema,
        query: str,
        variable_values: dict[str, Any] | None,
        operation_name: str | None,
        root_value: Any,
        context_value: Any,
    ) -> Any:
        from ..execution.collect_fields import FragmentDetails
        from ..execution.values import get_variable_values
        from ..language import parse
        from ..language.ast import FragmentDefinitionNode

        request_id = uuid4().hex
        started_at = self.clock()
        document = parse(query)
        operation = self._select_operation(document, operation_name)
        boundaries: list[str] = []

        bypass_reason = self._bypass_reason(document, operation)
        if bypass_reason is not None:
            boundaries.append(bypass_reason)
            return self._finish_bypass(
                execute,
                schema,
                document,
                variable_values,
                operation_name,
                root_value,
                context_value,
                request_id,
                started_at,
                boundaries,
            )

        # Fragment variable definitions have been bypassed above, so no
        # fragment variable signatures need to be planned here.
        fragments: dict[str, FragmentDetails] = {
            definition.name.value: FragmentDetails(definition, None)
            for definition in document.definitions
            if isinstance(definition, FragmentDefinitionNode)
        }

        coerced = get_variable_values(
            schema,
            operation.variable_definitions or (),
            variable_values or {},
        )
        if isinstance(coerced, list):
            boundaries.append("Variable coercion failed; executed without caching.")
            return self._finish_bypass(
                execute,
                schema,
                document,
                variable_values,
                operation_name,
                root_value,
                context_value,
                request_id,
                started_at,
                boundaries,
            )

        plan = self._plan_root_fields(schema, fragments, coerced, operation)

        query_type = _query_type(schema)
        wrapped = self._wrap_root_fields(query_type)
        store = ReadStore(self, request_id)
        token = _current_store.set(store)
        try:
            result = execute(
                schema,
                document,
                root_value=root_value,
                context_value=context_value,
                variable_values=variable_values,
                operation_name=operation_name,
            )
        except BaseException:
            _current_store.reset(token)
            self._restore_root_fields(wrapped)
            raise
        if is_awaitable(result):

            async def finish_async() -> CachedExecutionResult:
                try:
                    execution_result = await result
                    return self._record(
                        request_id,
                        execution_result,
                        store,
                        plan,
                        boundaries,
                        started_at,
                    )
                finally:
                    _current_store.reset(token)
                    self._restore_root_fields(wrapped)

            return finish_async()
        _current_store.reset(token)
        self._restore_root_fields(wrapped)
        return self._record(request_id, result, store, plan, boundaries, started_at)

    def _record(
        self,
        request_id: str,
        result: ExecutionResult,
        store: ReadStore,
        plan: list[FieldScope],
        boundaries: list[str],
        started_at: float,
    ) -> CachedExecutionResult:
        self._reconcile(plan, store, boundaries)
        cached = CachedExecutionResult(
            request_id,
            result,
            list(store.reads),
            plan,
            boundaries,
            started_at,
        )
        self.history.append(cached)
        return cached

    def _plan_root_fields(
        self,
        schema: GraphQLSchema,
        fragments: dict[str, FragmentDetails],
        variable_values: VariableValues,
        operation: OperationDefinitionNode,
    ) -> list[FieldScope]:
        from ..execution.collect_fields import collect_fields
        from ..execution.values import get_argument_values

        query_type = _query_type(schema)
        collected = collect_fields(
            schema, fragments, variable_values, query_type, operation
        )
        plan: list[FieldScope] = []
        for response_key, field_details_list in collected.grouped_field_set.items():
            nodes = [details.node for details in field_details_list]
            node = nodes[0]
            field_def = query_type.fields[node.name.value]
            qualifier = get_argument_values(field_def, node, variable_values)
            identity = _field_identity(
                query_type.name, node.name.value, qualifier, nodes
            )
            plan.append(
                FieldScope(
                    response_key,
                    query_type.name,
                    node.name.value,
                    _freeze(qualifier),
                    identity,
                    included=True,
                )
            )

        for node, qualifier in self._skipped_root_fields(
            schema, operation, fragments, variable_values
        ):
            field_def = query_type.fields[node.name.value]
            identity = _field_identity(
                query_type.name, node.name.value, qualifier, [node]
            )
            response_key = node.alias.value if node.alias else node.name.value
            plan.append(
                FieldScope(
                    response_key,
                    query_type.name,
                    node.name.value,
                    _freeze(qualifier),
                    identity,
                    included=False,
                )
            )
        return plan

    def _skipped_root_fields(
        self,
        schema: GraphQLSchema,
        operation: OperationDefinitionNode,
        fragments: dict[str, FragmentDetails],
        variable_values: VariableValues,
    ) -> list[tuple[FieldNode, dict]]:
        from ..execution.collect_fields import does_fragment_condition_match
        from ..execution.values import get_argument_values, get_directive_values
        from ..language.ast import FragmentDefinitionNode
        from ..type import GraphQLIncludeDirective, GraphQLSkipDirective

        query_type = _query_type(schema)
        skipped: list[tuple[FieldNode, dict]] = []

        def includes(node: Any) -> bool:
            skip = get_directive_values(GraphQLSkipDirective, node, variable_values)
            if skip and skip["if"]:
                return False
            include = get_directive_values(
                GraphQLIncludeDirective, node, variable_values
            )
            return not (include and not include["if"])

        def record_skipped(node: FieldNode) -> None:
            field_def = query_type.fields.get(node.name.value)
            # Fields inside a non-applicable fragment are not root Query
            # reads, so they have no scope to plan or audit here.
            if field_def is None:
                return
            qualifier = get_argument_values(field_def, node, variable_values)
            skipped.append((node, qualifier))

        def walk(
            selection_set: SelectionSetNode,
            active: bool,
            visited: frozenset[str],
        ) -> None:
            for node in selection_set.selections:
                if isinstance(node, FieldNode):
                    if not (active and includes(node)):
                        record_skipped(node)
                elif isinstance(node, InlineFragmentNode):
                    child_active = (
                        active
                        and includes(node)
                        and (does_fragment_condition_match(schema, node, query_type))
                    )
                    walk(node.selection_set, child_active, visited)
                elif isinstance(node, FragmentSpreadNode):
                    name = node.name.value
                    if name in visited:
                        continue
                    fragment: FragmentDefinitionNode = fragments[name].definition
                    child_active = (
                        active
                        and includes(node)
                        and (
                            does_fragment_condition_match(schema, fragment, query_type)
                        )
                    )
                    walk(
                        fragment.selection_set,
                        child_active,
                        visited | {name},
                    )

        walk(operation.selection_set, True, frozenset())
        return skipped

    def _wrap_root_fields(
        self, query_type: GraphQLObjectType
    ) -> list[tuple[GraphQLField, Any]]:
        wrapped: list[tuple[GraphQLField, Any]] = []
        for field in query_type.fields.values():
            original = field.resolve
            field.resolve = self._make_resolver(original)
            wrapped.append((field, original))
        return wrapped

    def _restore_root_fields(self, wrapped: list[tuple[GraphQLField, Any]]) -> None:
        for field, original in wrapped:
            field.resolve = original

    def _make_resolver(self, original: Callable | None) -> Callable:
        from ..execution import default_field_resolver

        resolve = original or default_field_resolver

        def cached_resolver(root: Any, info: Any, **kwargs: Any) -> Any:
            store = _current_store.get()
            if store is None:  # pragma: no cover - set by execute for every run
                return resolve(root, info, **kwargs)
            # Nested fields belong to entities with no known identity.
            if info.path.prev is not None:
                return resolve(root, info, **kwargs)
            identity = _field_identity(
                info.parent_type.name,
                info.field_name,
                kwargs,
                info.field_nodes,
            )
            return store.get_or_fetch(identity, resolve, root, info, kwargs)

        return cached_resolver

    def _reconcile(
        self,
        plan: list[FieldScope],
        store: ReadStore,
        boundaries: list[str],
    ) -> None:
        executed = {read.identity for read in store.reads}
        for scope in plan:
            if not scope.included:
                boundaries.append(
                    f"Skipped field '{scope.response_key}' was not executed;"
                    " it must not be treated as fetched empty data."
                )
            elif scope.identity not in executed:
                boundaries.append(
                    f"Field '{scope.response_key}' produced no successful read;"
                    " nothing was cached for it."
                )

    def _select_operation(
        self, document: DocumentNode, operation_name: str | None
    ) -> OperationDefinitionNode:
        from ..utilities.get_operation_ast import get_operation_ast

        operation = get_operation_ast(document, operation_name)
        if operation is None:
            msg = "Must provide a single operation or an operation name."
            raise ValueError(msg)
        return operation

    def _bypass_reason(
        self, document: DocumentNode, operation: OperationDefinitionNode
    ) -> str | None:
        from ..language.ast import FragmentDefinitionNode, OperationType

        if operation.operation is not OperationType.QUERY:
            return (
                f"Operation '{operation.operation.value}' has side effects or"
                " streams results; executed without caching."
            )
        for definition in document.definitions:
            if (
                isinstance(definition, FragmentDefinitionNode)
                and definition.variable_definitions
            ):
                return (
                    "Document uses fragment variable definitions; their scopes"
                    " cannot be planned with root-field identities, executed"
                    " plainly."
                )
            directive_name = self._incremental_directive(definition)
            if directive_name:
                return (
                    f"Document uses @{directive_name}; incremental payloads are"
                    " not cached, executed plainly."
                )
        return None

    def _incremental_directive(self, node: Any) -> str | None:
        for directive in getattr(node, "directives", None) or ():
            if directive.name.value in ("defer", "stream"):
                return directive.name.value
        selection_set = getattr(node, "selection_set", None)
        if selection_set is not None:
            for selection in selection_set.selections:
                directive_name = self._incremental_directive(selection)
                if directive_name:
                    return directive_name
        return None

    def _finish_bypass(
        self,
        execute: Callable,
        schema: GraphQLSchema,
        document: DocumentNode,
        variable_values: dict[str, Any] | None,
        operation_name: str | None,
        root_value: Any,
        context_value: Any,
        request_id: str,
        started_at: float,
        boundaries: list[str],
    ) -> Any:
        result = execute(
            schema,
            document,
            root_value=root_value,
            context_value=context_value,
            variable_values=variable_values,
            operation_name=operation_name,
        )

        def record(execution_result: ExecutionResult) -> CachedExecutionResult:
            cached = CachedExecutionResult(
                request_id, execution_result, [], [], boundaries, started_at
            )
            self.history.append(cached)
            return cached

        if is_awaitable(result):

            async def finish() -> CachedExecutionResult:
                return record(await result)

            return finish()
        return record(result)

    def bypass_reason(
        self,
        query: str | DocumentNode,
        operation_name: str | None = None,
    ) -> str | None:
        """Return why a query cannot be cached, or None when it can be cached.

        This makes the reuse boundary explicit before any backend call:
        mutations, subscriptions, fragment variable definitions and
        incremental directives are executed plainly without caching.

        :param query: Query text, or a document parsed with experimental
            options such as fragment arguments.
        :param operation_name: Name of the operation when the document holds
            several operations.
        :returns: A human-readable reason, or None when caching applies.

        >>> from graphql import ResponseCache
        >>> cache = ResponseCache()
        >>> cache.bypass_reason("{ ping }") is None
        True
        >>> reason = cache.bypass_reason("mutation { touch }")
        >>> reason.startswith("Operation 'mutation'")
        True
        """
        from ..language import parse

        document = parse(query) if isinstance(query, str) else query
        operation = self._select_operation(document, operation_name)
        return self._bypass_reason(document, operation)

    def find_report(self, request_id: str) -> CachedExecutionResult | None:
        """Return the audit record of a previously run request, if known.

        An old report can therefore be reopened after its cached entry has
        expired and still reveal which entry it used at the time.

        :param request_id: The identifier carried on the original result.
        :returns: The matching record, or None when the id is unknown.

        >>> from graphql import build_schema, ResponseCache
        >>> schema = build_schema("type Query { ping: String }")
        >>> class Root:
        ...     def ping(self, _info): return "pong"
        >>> cache = ResponseCache()
        >>> result = cache.execute_sync(schema, "{ ping }", root_value=Root())
        >>> reopened = cache.find_report(result.request_id)
        >>> reopened is result
        True
        >>> cache.find_report("missing") is None
        True
        """
        for record in self.history:
            if record.request_id == request_id:
                return record
        return None

    def explain(self, record: CachedExecutionResult) -> dict[str, Any]:
        """Summarize the actual call counts and reuse boundaries of a request.

        :param record: The cached result returned by execute or execute_sync.
        :returns: A plain dictionary with call counts, displayed data, the
            planned qualification scopes, the recorded reads and boundaries.

        >>> from graphql import build_schema, ResponseCache
        >>> schema = build_schema("type Query { ping: String }")
        >>> class Root:
        ...     def ping(self, _info): return "pong"
        >>> cache = ResponseCache()
        >>> record = cache.execute_sync(schema, "{ ping }", root_value=Root())
        >>> summary = cache.explain(record)
        >>> summary["backend_calls"], summary["cache_hits"]
        (1, 0)
        >>> summary["displayed_data"]
        {'ping': 'pong'}
        """
        return {
            "request_id": record.request_id,
            "started_at": record.started_at,
            "backend_calls": record.fetch_count,
            "cache_hits": record.hit_count,
            "displayed_data": record.data,
            "planned_scopes": [
                {
                    "response_key": scope.response_key,
                    "field": scope.field_name,
                    "qualifier": scope.qualifier,
                    "included": scope.included,
                    "identity": scope.identity,
                }
                for scope in record.plan
            ],
            "reads": [
                {
                    "kind": read.kind,
                    "identity": read.identity,
                    "value": read.value,
                    "fetched_at": read.fetched_at,
                    "expires_at": read.expires_at,
                    "source_request_id": read.source_request_id,
                }
                for read in record.reads
            ],
            "boundaries": record.boundaries,
        }
