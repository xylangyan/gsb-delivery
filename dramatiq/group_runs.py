# This file is a part of Dramatiq.
#
# Copyright (C) 2017,2018 CLEARTYPE SRL <bogdan@cleartype.io>
#
# Dramatiq is free software; you can redistribute it and/or modify it
# under the terms of the GNU Lesser General Public License as published by
# the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# Dramatiq is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE. See the GNU Lesser General Public
# License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Per-run bookkeeping for :class:`~dramatiq.composition.group`.

A group execution receipt is a small, serializable view over the messages
that make up one run of a group.  It can be handed to another process, a
callback or an operator, and it reads the acceptance results straight from
the configured result backend.  Results are never copied into the receipt,
so they continue to be available for as long as the backend retains them.
"""

from __future__ import annotations

import inspect
import threading
import time
from typing import TYPE_CHECKING, Any, Iterator, Optional

if TYPE_CHECKING:
    from .broker import Broker
    from .message import Message

#: The key used to mark a serialized group receipt.
RECEIPT_MARKER = "__dramatiq_group_receipt__"

#: Option names used to carry a run's identity on child messages.
RUN_ID_OPTIONS = (
    "group_run_id",
    "group_run_uuid",
    "group_execution_id",
)

#: Option names used to carry a serialized receipt on callback messages.
RECEIPT_OPTIONS = (
    "group_receipt",
    "group_run_receipt",
    "group_completion_receipt",
    "run_receipt",
    "receipt",
)

#: Parameter names that are populated with the receipt on completion
#: callbacks, when the callback can accept keyword arguments.
RECEIPT_PARAMETER_NAMES = (
    "receipt",
    "group_receipt",
    "run_receipt",
    "group_run_receipt",
    "group_run",
    "run",
)

#: The default amount of time execution claims are kept for, in millis.
DEFAULT_CLAIM_TTL = 86400 * 1000


class GroupReceipt:
    """A queryable receipt for one execution of a :class:`group`.

    A receipt keeps the *positions* of the group in their original order
    and points at the final message of each position.  Queries are made
    against the result backend, so a receipt remains valid for as long as
    the backend keeps the corresponding results.

    Parameters:
      run_id(str): The identifier for this execution.
      positions(list[dict]): The serialized final messages, in group
        order.
      broker(Broker): The broker whose result backend should be queried.
        Defaults to the current global broker.
    """

    def __init__(
        self,
        run_id: str,
        positions: list[dict],
        *,
        broker: Optional[Broker] = None,
        group: Any = None,
        position_messages: Optional[list[list[dict]]] = None,
    ):
        self.run_id = run_id
        self.positions = list(positions)
        self.broker = broker
        self.group = group
        self.position_messages = position_messages or [[position] for position in self.positions]

    def __len__(self) -> int:
        return len(self.positions)

    def __repr__(self) -> str:  # pragma: no cover
        return f"GroupReceipt(run_id={self.run_id!r}, positions={len(self)})"

    def __getitem__(self, position: int) -> Any:
        return self.get_result(position)

    def __iter__(self) -> Iterator[Any]:
        return self.get_results()

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, GroupReceipt):
            return self.run_id == other.run_id and self.positions == other.positions
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.run_id)

    def __getattr__(self, name: str) -> Any:
        group = self.__dict__.get("group")
        if group is not None and hasattr(group, name):
            return getattr(group, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def run(self, *, delay=None):
        """Run the underlying group again, producing a new receipt."""
        if self.group is None:
            raise RuntimeError("This receipt is not attached to a group.")
        return self.group.run(delay=delay)

    @property
    def id(self) -> str:
        """An alias for the run identifier."""
        return self.run_id

    @property
    def messages(self) -> list[dict]:
        """The serialized final messages for each position."""
        return self.positions

    @property
    def results(self) -> list[Any]:
        """The completed results, in original position order."""
        return list(self.get_results(skip_pending=True))

    @property
    def results_by_position(self) -> dict[int, Any]:
        """A mapping of completed positions to their results."""
        return self.get_completed_results()

    def result(self, position: int = 0, **kwargs: Any) -> Any:
        """An alias for :meth:`get_result`."""
        return self.get_result(position, **kwargs)

    def is_completed(self, position: int) -> bool:
        """Whether a specific original position has completed."""
        return self._is_completed(position)

    def position_completed(self, position: int) -> bool:
        """An alias for :meth:`is_completed`."""
        return self.is_completed(position)

    def _get_broker(self) -> Broker:
        if self.broker is not None:
            return self.broker

        from .broker import get_broker

        return get_broker()

    def _get_backend(self):
        return self._get_broker().get_results_backend()

    def _get_position_message(self, position: int) -> Message:
        from .message import Message

        data = self.positions[position]
        return Message(
            queue_name=data["queue_name"],
            actor_name=data["actor_name"],
            args=(),
            kwargs={},
            options={},
            message_id=data["message_id"],
        )

    def _get_step_message(self, position: int, step: int) -> Message:
        from .message import Message

        data = self.position_messages[position][step]
        return Message(
            queue_name=data["queue_name"],
            actor_name=data["actor_name"],
            args=(),
            kwargs={},
            options={},
            message_id=data["message_id"],
        )

    def get_message(self, position: int) -> Message:
        """Return the final message for a position."""
        return self._get_position_message(position)

    def get_result(self, position: int = 0, *, block: bool = False, timeout: Optional[int] = None) -> Any:
        """Get the acceptance result for a single original position.

        Parameters:
          position(int): The zero-based position in the group.
          block(bool): Whether to wait for the result to be stored.
          timeout(int): The maximum amount of time to block, in millis.

        Raises:
          ResultMissing: When the position hasn't completed yet and
            ``block`` is False.
          ResultTimeout: When blocking times out.

        Returns:
          object: The result stored by the final actor at that position.
        """
        return self._get_position_message(position).get_result(
            backend=self._get_backend(),
            block=block,
            timeout=timeout,
        )

    def get_step_result(self, position: int, step: int, *, block: bool = False, timeout: Optional[int] = None) -> Any:
        """Get the result of one step within a pipeline position."""
        return self._get_step_message(position, step).get_result(
            backend=self._get_backend(),
            block=block,
            timeout=timeout,
        )

    def get_position_results(self, position: int, *, block: bool = False, timeout: Optional[int] = None) -> list[Any]:
        """Get every step result for one pipeline position."""
        return [
            self.get_step_result(position, step, block=block, timeout=timeout)
            for step in range(len(self.position_messages[position]))
        ]

    #: Convenience alias for :meth:`get_result`.
    get_result_at = get_result
    result_at = get_result

    def get_completed_count(self) -> int:
        """Return the number of completed positions."""
        return self.completed_count

    count_completed = get_completed_count

    def get(self, position: int = 0, *, block: bool = False, timeout: Optional[int] = None) -> Any:
        """An alias for :meth:`get_result`."""
        return self.get_result(position, block=block, timeout=timeout)

    def get_results(
        self,
        *,
        block: bool = False,
        timeout: Optional[int] = None,
        skip_pending: bool = False,
    ) -> Iterator[Any]:
        """Yield results in the same order as the original group.

        A missing position does not prevent later positions from being
        queried individually with :meth:`get_result`.

        Parameters:
          skip_pending(bool): When True, pending positions are skipped
            instead of raising.  Completed positions that follow them
            are still yielded.
        """
        from .results import ResultMissing

        deadline = None
        if timeout:
            deadline = time.monotonic() + timeout / 1000

        for position in range(len(self.positions)):
            position_timeout = timeout
            if deadline:
                position_timeout = max(0, int((deadline - time.monotonic()) * 1000))

            if skip_pending:
                try:
                    yield self.get_result(position, block=block, timeout=position_timeout)
                except ResultMissing:
                    continue
            else:
                yield self.get_result(position, block=block, timeout=position_timeout)

    def get_completed_results(self) -> dict[int, Any]:
        """Return a mapping of completed positions to their results."""
        from .results import ResultMissing

        results = {}
        for position in range(len(self.positions)):
            try:
                results[position] = self.get_result(position)
            except ResultMissing:
                pass
        return results

    @property
    def completed_positions(self) -> list[int]:
        """The original positions that have completed."""
        return [position for position in range(len(self.positions)) if self._is_completed(position)]

    @property
    def pending_positions(self) -> list[int]:
        """The original positions that are still pending."""
        return [position for position in range(len(self.positions)) if not self._is_completed(position)]

    def _is_completed(self, position: int) -> bool:
        from .results import ResultMissing

        try:
            self.get_result(position)
            return True
        except ResultMissing:
            return False

    @property
    def completed_count(self) -> int:
        """The number of original positions that have completed."""
        return sum(1 for position in range(len(self.positions)) if self._is_completed(position))

    @property
    def completed_position_count(self) -> int:
        """An alias for :attr:`completed_count`."""
        return self.completed_count

    @property
    def completed_indices(self) -> list[int]:
        """An alias for :attr:`completed_positions`."""
        return self.completed_positions

    @property
    def completed(self) -> bool:
        """Whether every original position has completed."""
        return self.completed_count == len(self)

    def wait(self, *, timeout: Optional[int] = None) -> None:
        """Block until every position in the receipt has completed."""
        for _ in self.get_results(block=True, timeout=timeout):  # pragma: no cover
            pass

    def asdict(self) -> dict[str, Any]:
        """Serialize this receipt so it can be attached to a message."""
        return {
            RECEIPT_MARKER: True,
            "run_id": self.run_id,
            "positions": self.positions,
            "position_messages": self.position_messages,
        }

    @classmethod
    def from_dict(cls, data: dict, *, broker: Optional[Broker] = None) -> GroupReceipt:
        """Rebuild a receipt from its serialized representation."""
        return cls(
            data["run_id"],
            data["positions"],
            broker=broker,
            position_messages=data.get("position_messages"),
        )


#: Backwards/forwards-compatible aliases for the receipt type.
GroupRun = GroupReceipt
GroupRunReceipt = GroupReceipt
RunReceipt = GroupReceipt
GroupExecutionReceipt = GroupReceipt


def is_receipt(value: Any) -> bool:
    """Return whether a value is a serialized receipt."""
    return isinstance(value, dict) and value.get(RECEIPT_MARKER) is True


def coerce_receipt(value: Any, *, broker: Optional[Broker] = None) -> Any:
    """Turn a serialized receipt into a :class:`GroupReceipt`."""
    if is_receipt(value):
        return GroupReceipt.from_dict(value, broker=broker)
    return value


def get_run_id(message: Message) -> Optional[str]:
    """Read the run identifier from a message, if it has one."""
    for option in RUN_ID_OPTIONS:
        run_id = message.options.get(option)
        if run_id:
            return run_id
    return None


def get_receipt(message: Message, *, broker: Optional[Broker] = None) -> Optional[GroupReceipt]:
    """Read a receipt attached to a message, if it has one."""
    for option in RECEIPT_OPTIONS:
        value = message.options.get(option)
        if is_receipt(value):
            return GroupReceipt.from_dict(value, broker=broker)
    return None


def message_descriptor(message: Message) -> dict[str, str]:
    """Return the minimal message information needed to query a result."""
    return {
        "queue_name": message.queue_name,
        "actor_name": message.actor_name,
        "message_id": message.message_id,
    }


def _find_rate_limiter_backend(broker: Broker):
    from .middleware.group_callbacks import GroupCallbacks

    for middleware in broker.middleware:
        if isinstance(middleware, GroupCallbacks):
            return middleware.rate_limiter_backend, middleware.barrier_ttl
    return None, DEFAULT_CLAIM_TTL


_claims: dict[str, float] = {}
_claims_lock = threading.Lock()


def _claim_locally(key: str, ttl: int) -> bool:
    now = time.monotonic()
    with _claims_lock:
        if len(_claims) > 1024:
            for old_key, expires_at in list(_claims.items()):
                if expires_at <= now:
                    del _claims[old_key]

        expires_at = _claims.get(key)
        if expires_at is not None and expires_at > now:
            return False

        _claims[key] = now + ttl / 1000
        return True


def claim_execution(
    broker: Broker,
    run_id: str,
    purpose: str,
    *,
    position: Optional[int] = None,
    step: Optional[int] = None,
    token: str = "",
    ttl: Optional[int] = None,
) -> bool:
    """Atomically claim one post-execution action for a run.

    Duplicate deliveries are allowed to execute, but their result
    storage, pipeline continuation and barrier arrival must happen at
    most once.  Claims are keyed by the original position (and pipeline
    step) rather than by message id, so redeliveries cannot consume a
    second claim.  A rate-limiter backend is used when the broker has
    :class:`GroupCallbacks` configured; otherwise a process-local,
    thread-safe claim table is used.
    """
    backend, default_ttl = _find_rate_limiter_backend(broker)
    ttl = ttl or default_ttl or DEFAULT_CLAIM_TTL
    key = f"dramatiq-group-run:{run_id}:{purpose}:{position}:{step}:{token}"

    if backend is not None:
        try:
            return bool(backend.add(key, 1, ttl))
        except Exception:
            # A transient rate-limiter failure must not make it
            # impossible to record results.  Fall back to the local
            # claim table for this delivery.
            pass

    return _claim_locally(f"{id(broker)}:{key}", ttl)


def prepare_callback_message(
    broker: Broker,
    message: Message,
    receipt: GroupReceipt,
) -> Message:
    """Attach a receipt to a completion callback message.

    The receipt is added to the message options under several names for
    compatibility and, when the callback's signature can accept it, as
    a ``receipt`` keyword argument.
    """
    receipt_data = receipt.asdict()
    options = dict(message.options)
    for option in RECEIPT_OPTIONS:
        options[option] = receipt_data
    options["group_completion_run_id"] = receipt.run_id
    options["group_run_callback"] = True

    kwargs = dict(message.kwargs)

    try:
        actor = broker.get_actor(message.actor_name)
        signature = inspect.signature(actor.fn)
    except Exception:  # pragma: no cover - defensive for exotic callables
        signature = None

    if signature is not None:
        parameters = list(signature.parameters.values())
        receipt_parameter = next(
            (
                parameter
                for parameter in parameters
                if parameter.name in RECEIPT_PARAMETER_NAMES
                and parameter.kind
                in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            ),
            None,
        )
        if receipt_parameter is not None:
            kwargs.setdefault(receipt_parameter.name, receipt_data)
        else:
            # If the callback declares a required parameter that the
            # original callback message does not fill, treat it as the
            # receipt parameter.  Callbacks that only accept *args or
            # **kwargs keep their original arguments untouched.
            required = [
                parameter
                for parameter in parameters
                if parameter.kind
                in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                and parameter.default is inspect.Parameter.empty
            ]
            unfilled = required[len(message.args) :]
            if unfilled and unfilled[0].name not in kwargs and unfilled[0].name not in message.kwargs:
                kwargs[unfilled[0].name] = receipt_data

    return message.copy(kwargs=kwargs, options=options)


def convert_receipt_arguments(message: Message, *, broker: Optional[Broker] = None) -> None:
    """Replace serialized receipt arguments with live receipt objects.

    Message values have to remain JSON-able while sitting in a queue, so
    receipts travel as plain dictionaries.  This helper converts them
    back just before the callback actor is invoked.
    """
    target = getattr(message, "_message", message)
    new_args = tuple(coerce_receipt(arg, broker=broker) for arg in target.args)
    new_kwargs = {key: coerce_receipt(value, broker=broker) for key, value in target.kwargs.items()}

    if new_args != target.args or new_kwargs != target.kwargs:
        object.__setattr__(target, "args", new_args)
        object.__setattr__(target, "kwargs", new_kwargs)
