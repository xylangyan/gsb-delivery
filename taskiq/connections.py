"""Connection sharing for tasks that poll external collection sources.

A task opts into connection sharing with a message label. The receiver reads
the label after ``pre_execute`` and binds the version that is effective at
that moment to the whole delivery. Every task, dependency and worker-side
middleware callback can then obtain the same lease.

A connection is opened once for a source/version pair. Concurrent deliveries
join the same open operation; the connection is closed after the last delivery
that uses it has finished.
"""

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from logging import getLogger
from typing import Any, Protocol, TypeAlias, runtime_checkable

from taskiq.utils import maybe_awaitable

logger = getLogger("taskiq.connections")

CONNECTION_SOURCE_LABEL = "connection_source"
CONNECTION_OPT_IN_LABEL = "shared_connection"

SOURCE_LABELS: tuple[str, ...] = (
    "connection_source",
    "shared_connection_source",
    "collection_source",
    "crawl_source",
    "crawler_source",
    "collector_source",
    "task_source",
    "feeds_source",
    "feed_source",
    "feed_name",
    "source_name",
    "source_id",
    "partner_source",
    "connection_key",
    "source",
)
EXPLICIT_SOURCE_LABELS: frozenset[str] = frozenset(
    {
        "connection_source",
        "shared_connection_source",
        "collection_source",
        "crawl_source",
        "crawler_source",
        "collector_source",
        "task_source",
        "feeds_source",
        "feed_source",
        "feed_name",
        "source_name",
        "source_id",
        "partner_source",
        "connection_key",
    },
)
OPT_IN_LABELS: tuple[str, ...] = (
    "shared_connection",
    "shared_connections",
    "shared_connection_enabled",
    "share_connection",
    "share_connections",
    "share_source_connection",
    "source_connection_sharing",
    "connection_sharing",
    "connection_sharing_enabled",
    "use_shared_connection",
    "use_shared_connections",
    "use_connection_sharing",
    "use_connection_lease",
    "connection_lease",
    "lease_connection",
    "lease_connections",
    "reuse_connection",
    "reuse_connections",
    "pool_connections",
    "keep_connection",
    "pin_connection",
    "per_source_connections",
    "batch_connection",
    "batch_connections",
    "connection_scope",
    "connection_mode",
    "connection_policy",
    "connection_strategy",
    "shared",
    "share",
    "lease",
    "reuse",
)

OpenResult: TypeAlias = Any
CloseCallback: TypeAlias = Callable[[str, Any, Any], Awaitable[None] | None]


@runtime_checkable
class ConnectionProvider(Protocol):
    """Provider that opens and closes collection-source connections."""

    def get_version(self, source: str) -> Any:
        """
        Return the configuration version that is effective right now.

        :param source: collection source name.
        :return: effective version.
        """

    async def open(self, source: str, version: Any) -> Any:
        """
        Open one connection for a source and version.

        :param source: collection source name.
        :param version: configuration version.
        :return: opened connection.
        """

    async def close(self, source: str, version: Any, connection: Any) -> None:
        """
        Close a connection after its last delivery has finished.

        :param source: collection source name.
        :param version: version the connection belongs to.
        :param connection: opened connection.
        """


@dataclass(frozen=True, slots=True, eq=False)
class ConnectionLease:
    """Connection and configuration version bound to one delivery."""

    source: str
    version: Any
    connection: Any
    _batch: Any = field(default=None, repr=False, compare=False)

    @property
    def batch(self) -> Any:
        """A stable batch marker of the connection, when the provider has one."""
        for name in ("batch", "batch_number", "api_batch", "interface_batch"):
            value = getattr(self.connection, name, None)
            if value is not None:
                return value
        return None

    def __repr__(self) -> str:
        return (
            f"ConnectionLease(source={self.source!r}, "
            f"version={self.version!r}, connection={self.connection!r})"
        )


ConnectionContext = ConnectionLease
TaskiqConnection = ConnectionLease


@dataclass(frozen=True, slots=True)
class ConnectionVersion:
    """Resolved configuration version bound to a delivery."""

    value: Any

    def __str__(self) -> str:
        return str(self.value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ConnectionVersion):
            return self.value == other.value
        return self.value == other

    def __hash__(self) -> int:
        return hash(self.value)


@dataclass(frozen=True, slots=True)
class ConnectionBatch:
    """Batch marker of the connection bound to a delivery."""

    value: Any

    def __str__(self) -> str:
        return str(self.value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ConnectionBatch):
            return self.value == other.value
        return self.value == other

    def __hash__(self) -> int:
        return hash(self.value)


@dataclass(frozen=True, slots=True)
class CollectionSource:
    """Collection source bound to a delivery."""

    name: str

    def __str__(self) -> str:
        return self.name

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CollectionSource):
            return self.name == other.name
        return self.name == other

    def __hash__(self) -> int:
        return hash(self.name)


@dataclass(frozen=True, slots=True)
class ConnectionRequest:
    """Connection sources requested by one delivery."""

    sources: tuple[str, ...]
    explicit: bool = True


class PinnedConnectionLease:
    """Binds an already resolved lease to the rest of a delivery."""

    def __init__(self, lease: ConnectionLease) -> None:
        self.lease = lease


class _ConnectionBatch:
    """State of one source/version connection."""

    __slots__ = (
        "close_started",
        "connection",
        "error",
        "open_task",
        "removed",
        "source",
        "users",
        "version",
    )

    def __init__(self, source: str, version: Any) -> None:
        self.source = source
        self.version = version
        self.users = 0
        self.connection: Any = None
        self.error: BaseException | None = None
        self.open_task: asyncio.Task[None] | None = None
        self.close_started = False
        self.removed = False


class _DeliveryBinding:
    """Leases acquired by one delivery; releases them exactly once."""

    def __init__(self, manager: "SourceConnectionLeases") -> None:
        self.manager = manager
        self.leases: dict[str, ConnectionLease] = {}
        self._released = False

    @property
    def primary(self) -> ConnectionLease | None:
        """Lease used for single-source convenience accessors."""
        if not self.leases:
            return None
        return next(iter(self.leases.values()))

    def add(self, lease: ConnectionLease) -> None:
        """Register one acquired lease."""
        self.leases[lease.source] = lease

    @property
    def leased(self) -> dict[str, ConnectionLease]:
        """Leases currently held by this delivery."""
        return dict(self.leases)

    async def release(self) -> None:
        """Release every lease; safe to call more than once."""
        if self._released:
            return
        self._released = True
        for lease in reversed(list(self.leases.values())):
            try:
                await self.manager.release(lease)
            except BaseException as exc:
                logger.exception(
                    "Cannot release connection for source %s: %r",
                    lease.source,
                    exc,
                )


class SourceConnectionLeases:
    """Share connections per collection source across version changes."""

    def __init__(
        self,
        provider: Any,
        version_provider: Any | None = None,
        auto_share: bool = False,
    ) -> None:
        self.provider = provider
        self.version_provider = version_provider or provider
        self.auto_share = auto_share
        self._batches: list[_ConnectionBatch] = []
        self._lock = asyncio.Lock()

    @property
    def known_sources(self) -> frozenset[str]:
        """Sources that currently have an open or opening batch."""
        return frozenset(batch.source for batch in self._batches)

    async def lease(self, source: str, version: Any = None) -> ConnectionLease:
        """
        Pin the currently effective version and wait for its connection.

        The version is resolved once per call. Concurrent waiters for the same
        version share one open operation. A cancelled waiter only leaves its
        own slot; it never cancels or releases a connection used by other
        deliveries.

        :param source: collection source name.
        :param version: explicit version, defaults to the effective version.
        :raises BaseException: the open error observed by the current waiters.
        :return: lease bound to this delivery.
        """
        if version is None:
            version = await self._get_version(source)
        async with self._lock:
            batch = self._find_batch(source, version)
            if batch is None:
                batch = _ConnectionBatch(source, version)
                self._batches.append(batch)
            batch.users += 1
            if batch.open_task is None:
                batch.open_task = asyncio.ensure_future(self._open(batch))

        try:
            await asyncio.shield(batch.open_task)
        except BaseException:
            await self._leave(batch)
            raise

        return ConnectionLease(
            source=source,
            version=batch.version,
            connection=batch.connection,
            _batch=batch,
        )

    async def release(self, lease: ConnectionLease) -> None:
        """
        Release a lease acquired by :meth:`lease`.

        :param lease: lease to release.
        """
        batch = lease._batch  # noqa: SLF001
        if not isinstance(batch, _ConnectionBatch):
            return
        await self._leave(batch)

    async def _get_version(self, source: str) -> Any:  # noqa: PLR0911
        provider = self.version_provider
        for name in (
            "get_version",
            "current_version",
            "effective_version",
            "get_effective_version",
            "version_for",
            "get_config_version",
            "current_config_version",
            "get_config",
            "config_version",
            "get_active_version",
            "active_version",
        ):
            getter = getattr(provider, name, None)
            if callable(getter):
                return await _call_version_getter(getter, source)

        version = getattr(provider, "version", None)
        if callable(version):
            return await _call_version_getter(version, source)
        if version is not None:
            return version

        versions = getattr(provider, "versions", None)
        if isinstance(versions, Mapping):
            return versions[source]

        configs = getattr(provider, "configs", None)
        if isinstance(configs, Mapping):
            return configs[source]

        if isinstance(provider, Mapping):
            return provider[source]

        if callable(provider):
            return await _call_version_getter(provider, source)

        raise TypeError(
            "Connection provider must expose get_version(source) "
            "or an effective version value.",
        )

    def _find_batch(self, source: str, version: Any) -> _ConnectionBatch | None:
        version_key = _version_key(version)
        for batch in self._batches:
            if (
                batch.source == source
                and _version_key(batch.version) == version_key
                and not batch.removed
                and not batch.close_started
                and batch.error is None
            ):
                return batch
        return None

    async def _open(self, batch: _ConnectionBatch) -> None:
        try:
            batch.connection = await _call_open(
                self.provider,
                batch.source,
                batch.version,
            )
        except BaseException as exc:
            batch.error = exc
            async with self._lock:
                self._remove_batch(batch)
            raise

    async def _leave(self, batch: _ConnectionBatch) -> None:
        close_connection = False
        cancel_open = False
        async with self._lock:
            batch.users -= 1
            if batch.users > 0:
                return

            self._remove_batch(batch)
            if batch.error is not None:
                return

            if batch.connection is None:
                if batch.open_task is not None and not batch.open_task.done():
                    cancel_open = True
                else:
                    return
            elif not batch.close_started:
                batch.close_started = True
                close_connection = True

        if cancel_open and batch.open_task is not None:
            batch.open_task.cancel()
            await asyncio.gather(batch.open_task, return_exceptions=True)
            if batch.connection is not None and not batch.close_started:
                batch.close_started = True
                close_connection = True
            else:
                return

        if close_connection and batch.connection is not None:
            try:
                await _call_close(
                    self.provider,
                    batch.source,
                    batch.version,
                    batch.connection,
                )
            except BaseException as exc:
                logger.exception(
                    "Cannot close connection for source %s: %r",
                    batch.source,
                    exc,
                )

    def _remove_batch(self, batch: _ConnectionBatch) -> None:
        batch.removed = True
        if batch in self._batches:
            self._batches.remove(batch)

    async def release_all(self) -> None:
        """Alias for :meth:`close_all`."""
        await self.close_all()

    async def close_all(self) -> None:
        """Close every connection owned by this manager."""
        for batch in list(self._batches):
            self._remove_batch(batch)
            if batch.error is not None or batch.connection is None:
                continue
            if batch.close_started:
                continue
            batch.close_started = True
            try:
                await _call_close(
                    self.provider,
                    batch.source,
                    batch.version,
                    batch.connection,
                )
            except BaseException as exc:
                logger.exception(
                    "Cannot close connection for source %s: %r",
                    batch.source,
                    exc,
                )


def parse_connection_request(labels: Mapping[str, Any]) -> ConnectionRequest | None:
    """
    Read connection-sharing opt-in and source labels from a message.

    The source is accepted from several conventional label names. Generic
    ``source`` only enables sharing together with an explicit opt-in label, so
    unrelated labels don't turn this feature on by accident.

    :param labels: message labels read after ``pre_execute``.
    :return: requested sources or None when the task didn't opt in.
    """
    source_value: Any = None
    source_label: str | None = None
    for name in SOURCE_LABELS:
        if name in labels:
            source_value = labels[name]
            source_label = name
            break

    opt_in = False
    for name in OPT_IN_LABELS:
        if name not in labels:
            continue
        value = labels[name]
        if _is_enabled(value):
            opt_in = True
            if source_value is None and isinstance(value, str):
                lowered = value.strip().lower()
                if lowered not in _ENABLED_VALUES:
                    source_value = value
            break

    explicitly_shared = source_label in EXPLICIT_SOURCE_LABELS
    if source_value is None or not (opt_in or explicitly_shared):
        return None

    sources = _normalize_sources(source_value)
    if not sources:
        return None
    return ConnectionRequest(sources=sources, explicit=opt_in)


def _normalize_sources(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ()
        if "," in stripped:
            return tuple(part.strip() for part in stripped.split(",") if part.strip())
        return (stripped,)
    if isinstance(value, Iterable):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return (str(value),)


_ENABLED_VALUES: frozenset[str] = frozenset(
    {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
        "shared",
        "share",
        "source",
        "per_source",
        "per-source",
        "batch",
        "task",
        "lease",
        "reuse",
        "keep",
    },
)


def _is_enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in _ENABLED_VALUES


def _version_key(version: Any) -> Any:
    """Normalize a version value for equality checks."""
    if isinstance(version, ConnectionVersion):
        return version.value
    return version


def _positional_parameter_count(callable_obj: Any) -> int | None:
    try:
        signature = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return None
    count = 0
    for param in signature.parameters.values():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            count += 1
        elif param.kind == inspect.Parameter.VAR_POSITIONAL:
            return None
    return count


async def _call_version_getter(getter: Callable[..., Any], source: str) -> Any:
    """Call a version getter that may or may not accept the source name."""
    count = _positional_parameter_count(getter)
    result = getter() if count == 0 else getter(source)
    return await maybe_awaitable(result)


def _find_callable(provider: Any, names: Iterable[str]) -> Callable[..., Any] | None:
    for name in names:
        candidate = getattr(provider, name, None)
        if callable(candidate):
            return candidate
    return None


async def _call_open(provider: Any, source: str, version: Any) -> Any:
    if isinstance(provider, Mapping):
        return provider[(source, version)]
    opener = _find_callable(
        provider,
        (
            "open",
            "open_connection",
            "connect",
            "acquire",
            "get_connection",
            "get_conn",
            "create_connection",
            "start",
        ),
    )
    if opener is None:
        raise TypeError(
            "Connection provider must expose open(source, version).",
        )
    count = _positional_parameter_count(opener)
    if count == 0:
        result = opener()
    elif count == 1:
        names = _parameter_names(opener)
        name = names[0] if names else ""
        if name in {"version", "config", "config_version"}:
            result = opener(version)
        elif name in {"source", "source_name", "name"}:
            result = opener(source)
        else:
            result = opener(version)
    else:
        result = opener(source, version)
    return await maybe_awaitable(result)


async def _call_close(
    provider: Any,
    source: str,
    version: Any,
    connection: Any,
) -> None:
    if isinstance(provider, Mapping):
        close = getattr(connection, "close", None)
        if callable(close):
            await maybe_awaitable(close())
        return
    closer = _find_callable(
        provider,
        (
            "close",
            "close_connection",
            "disconnect",
            "release",
            "release_connection",
            "destroy",
            "shutdown",
        ),
    )
    if closer is None:
        return
    count = _positional_parameter_count(closer)
    if count == 0:
        result = closer()
    elif count == 1:
        name = _first_parameter_name(closer)
        if name in {"version", "config", "config_version"}:
            result = closer(version)
        else:
            result = closer(connection)
    elif count == 2:
        names = _parameter_names(closer)
        if names and names[0] in {"version", "config", "config_version"}:
            result = closer(version, connection)
        elif names and names[0] in {"source", "source_name", "name"}:
            result = closer(source, connection)
        else:
            result = closer(connection, version)
    else:
        result = closer(source, version, connection)
    await maybe_awaitable(result)


def _first_parameter_name(callable_obj: Any) -> str | None:
    names = _parameter_names(callable_obj)
    return names[0] if names else None


def _parameter_names(callable_obj: Any) -> list[str]:
    try:
        signature = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return []
    return [
        param.name
        for param in signature.parameters.values()
        if param.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]


def pick_lease(
    leases: Mapping[str, ConnectionLease] | None,
    source: str | None = None,
) -> ConnectionLease | None:
    """
    Pick one lease from the leases bound to a delivery.

    :param leases: leases bound to the current delivery.
    :param source: requested source, defaults to the only bound lease.
    :raises ValueError: if the source is ambiguous or unknown.
    :return: selected lease or None when there are no leases.
    """
    if not leases:
        return None
    if source is None:
        if len(leases) == 1:
            return next(iter(leases.values()))
        raise ValueError(
            "Several connection leases are bound to this delivery. "
            f"Please request one of: {sorted(leases)}.",
        )
    try:
        return leases[source]
    except KeyError as exc:
        raise ValueError(
            f"No connection lease is bound to source {source!r}.",
        ) from exc
