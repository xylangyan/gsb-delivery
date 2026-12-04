"""
logbook.audit
~~~~~~~~~~~~~

Offline reconciliation of archived Logbook receipts.

Archive tooling records the original log project for each receipt, the
handlers attached to loggers, application and context stack changes, task
context copies, and the log calls themselves.  This module replays those
compact work-order descriptions using the same ordering rules as Logbook
and reports, for every original record, which archive outlets received it,
which processors ran, and what stopped further dispatch.

No external log store is consulted.  Input is the synthetic work order and
the receipts mapping original numbers to log calls.

The replay is incremental:

* handler and processor stacks are persistent tuples, so a task copy shares
  its parent's snapshot rather than duplicating the application or task
  binding table;
* application and context stacks are merged once per snapshot and cached;
* records with the same snapshot, level, and raw extra reuse a cached
  dispatch outcome, so long intervals of stateless originals do not replay
  the same work item by item.

The public entry point is :func:`audit_shift`; :class:`WorkOrder` and
:class:`AuditReport` are also usable directly.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from logbook.base import (
    CRITICAL,
    DEBUG,
    ERROR,
    INFO,
    NOTICE,
    NOTSET,
    TRACE,
    WARNING,
)

LEVELS = {
    "CRITICAL": CRITICAL,
    "ERROR": ERROR,
    "WARNING": WARNING,
    "NOTICE": NOTICE,
    "INFO": INFO,
    "DEBUG": DEBUG,
    "TRACE": TRACE,
    "NOTSET": NOTSET,
}
_LEVEL_NAMES = {value: name for name, value in LEVELS.items()}

_APP = "application"
_LOGGER = "logger"
_CONTEXT = "context"

_PUSH = "push"
_POP = "pop"
_COPY = "copy"
_SINK = "sink"
_NULL = "null"


def _level(value):
    if isinstance(value, int):
        return value
    try:
        return LEVELS[str(value).upper()]
    except KeyError:
        raise ValueError(f"unknown log level {value!r}") from None


def _task_name(value):
    return None if value is None else str(value)


def _extra_items(value):
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return tuple(sorted((str(key), val) for key, val in value.items()))
    raise TypeError("record extra must be a mapping")


@dataclass(frozen=True)
class HandlerSpec:
    """Constant handler configuration from the work order.

    ``kind`` is ``"sink"`` for an archive outlet or ``"null"`` for a
    :class:`~logbook.NullHandler`.  ``filter_tag`` is the processed-tag
    equality test; ``None`` accepts every record.  ``bubble`` only affects
    sinks; a null handler stops when it is reached.
    """

    name: str
    kind: str = _SINK
    level: Any = NOTSET
    filter_tag: Any = None
    bubble: bool = False

    def __post_init__(self):
        if self.kind not in (_SINK, _NULL):
            raise ValueError(f"unknown handler kind {self.kind!r}")
        object.__setattr__(self, "level", _level(self.level))


@dataclass(frozen=True)
class ProcessorSpec:
    """A processor that assigns or appends one ``extra`` key.

    These are the only processor shapes the work order uses.  ``append``
    concatenates its value after whatever the record already has for the
    key.
    """

    name: str
    key: str = "tag"
    op: str = "set"
    value: Any = ""

    def __post_init__(self):
        if self.op not in ("set", "append"):
            raise ValueError(f"unknown processor operation {self.op!r}")

    def apply(self, extra):
        if self.op == "set":
            extra[self.key] = self.value
        else:
            extra[self.key] = str(extra.get(self.key, "")) + str(self.value)


@dataclass(frozen=True)
class StackEntry:
    """A name plus the push sequence that orders it among other stacks."""

    seq: int
    name: str


@dataclass(frozen=True)
class Event:
    """A stack change or a task context copy.

    ``scope`` is ``"application"``, ``"context"``, or ``"logger"`` for
    pushes and pops.  ``task`` identifies the context a context event
    modifies; ``None`` is the root context.  A copy event names the target
    ``task`` and the ``parent`` context it copies.
    """

    seq: int
    action: str
    scope: str | None = None
    name: str | None = None
    task: str | None = None
    parent: str | None = None


@dataclass(frozen=True)
class Record:
    """A log call, identified by its original number."""

    number: str
    seq: int
    level: Any
    task: str | None = None
    extra: tuple[tuple[str, Any], ...] = ()

    def raw_tag(self, key="tag"):
        return dict(self.extra).get(key, "")


@dataclass(frozen=True)
class Delivery:
    """One archive outlet that received a record.

    ``index`` is the zero-based position in the native call-side handler
    order, after logger handlers and before level/filter decisions.
    """

    handler: str
    tag: Any
    index: int


@dataclass(frozen=True)
class Decision:
    """One handler considered in native call-side order.

    ``outcome`` is ``"below-level"``, ``"filter-rejected"``, ``"delivered"``,
    ``"processed-no-delivery"``, ``"stopped"``, or ``"not-reached"``.
    ``processed`` records whether this check caused the processors to run.
    """

    handler: str
    index: int
    level: int
    tag: Any
    outcome: str
    reason: str | None
    processed: bool


@dataclass(frozen=True)
class Outcome:
    """A dispatch result shared by records with an identical snapshot."""

    deliveries: tuple[tuple[str, Any, int], ...]
    processors: tuple[str, ...]
    processed: bool
    final_tag: Any
    stop_handler: str | None
    stop_reason: str | None
    decisions: tuple[Decision, ...]


@dataclass(frozen=True)
class RecordResult:
    """The replay outcome for one original record."""

    number: str
    task: str | None
    level: int
    raw_tag: Any
    tag: Any
    deliveries: tuple[Delivery, ...]
    processors: tuple[str, ...]
    stopped_before_processing: bool
    stop_handler: str | None
    stop_reason: str | None
    decisions: tuple[Decision, ...]

    @property
    def archive_count(self):
        return len(self.deliveries)

    @property
    def delivered_by(self):
        """Names of the archive outlets that received the record."""
        return tuple(delivery.handler for delivery in self.deliveries)


@dataclass
class AuditReport:
    """Per-original results plus the shift-level tally."""

    results: list[RecordResult]
    _index: dict[str, RecordResult] = field(init=False, repr=False)

    def __post_init__(self):
        self._index = {result.number: result for result in self.results}

    def result(self, number):
        """Return the result for one original number."""
        try:
            return self._index[str(number)]
        except KeyError:
            raise KeyError(f"no such original record: {number}") from None

    def summary(self):
        """Tally outlets, stopping handlers, and unprocessed originals."""
        sinks = Counter()
        sink_tags = Counter()
        stops = Counter()
        never_processed = []
        for result in self.results:
            for delivery in result.deliveries:
                sinks[delivery.handler] += 1
                sink_tags[(delivery.handler, delivery.tag)] += 1
            if result.stop_handler is not None:
                stops[(result.stop_handler, result.stop_reason)] += 1
            if result.stopped_before_processing:
                never_processed.append(result.number)
        return {
            "records": len(self.results),
            "sinks": dict(sorted(sinks.items())),
            "sink_tags": [
                {"handler": handler, "tag": tag, "count": count}
                for (handler, tag), count in sorted(sink_tags.items())
            ],
            "stops": [
                {"handler": handler, "reason": reason, "count": count}
                for (handler, reason), count in sorted(stops.items())
            ],
            "never_processed": never_processed,
        }

    def as_dict(self):
        """Return a JSON-compatible report with per-original detail."""
        return {
            "summary": self.summary(),
            "records": [
                {
                    "number": result.number,
                    "task": result.task,
                    "level": _LEVEL_NAMES.get(result.level, result.level),
                    "raw_tag": result.raw_tag,
                    "tag": result.tag,
                    "deliveries": [
                        {
                            "handler": delivery.handler,
                            "tag": delivery.tag,
                            "index": delivery.index,
                        }
                        for delivery in result.deliveries
                    ],
                    "processors": list(result.processors),
                    "stopped_before_processing": result.stopped_before_processing,
                    "stop_handler": result.stop_handler,
                    "stop_reason": result.stop_reason,
                    "decisions": [
                        {
                            "handler": decision.handler,
                            "index": decision.index,
                            "level": decision.level,
                            "tag": decision.tag,
                            "outcome": decision.outcome,
                            "reason": decision.reason,
                            "processed": decision.processed,
                        }
                        for decision in result.decisions
                    ],
                }
                for result in self.results
            ],
        }


class WorkOrder:
    """The constant definitions and the ordered shift events.

    Stack snapshots and merged handler order are cached per work order (and
    per process for merged order), so repeated intervals with the same
    attachments reuse the same computed snapshot.
    """

    def __init__(
        self,
        handlers: Mapping[str, HandlerSpec],
        processors: Mapping[str, ProcessorSpec],
        records: list[Record],
        events: list[Event],
        logger_handlers: list[str] | None = None,
        *,
        tag_key: str = "tag",
        base_extra: Mapping[str, Any] | None = None,
    ):
        self.handlers = dict(handlers)
        self.processors = dict(processors)
        self.records = list(records)
        self.events = list(events)
        self.logger_handlers = tuple(logger_handlers or ())
        self.tag_key = tag_key
        self.base_extra = dict(base_extra or ())

        overlap = set(self.handlers) & set(self.processors)
        if overlap:
            raise ValueError(
                "handler and processor names must be unique: "
                + ", ".join(sorted(overlap))
            )
        for handler in self.handlers.values():
            if handler.kind == _NULL and handler.bubble:
                raise ValueError("a null handler cannot bubble")
        for name in self.logger_handlers:
            if name not in self.handlers:
                raise ValueError(f"unknown logger handler {name!r}")
        if len({event.seq for event in self.events}) != len(self.events):
            raise ValueError("event sequence numbers must be unique")
        if len({record.number for record in self.records}) != len(self.records):
            raise ValueError("record numbers must be unique")
        if len({record.seq for record in self.records}) != len(self.records):
            raise ValueError("record sequence numbers must be unique")
        if {record.seq for record in self.records} & {
            event.seq for event in self.events
        }:
            raise ValueError("record and event sequence numbers must be unique")

        # Per-instance caches: they are released with the work order instead
        # of holding snapshots for the lifetime of the process.
        self._merged_handler_cache = {}
        self._merged_processor_cache = {}
        self._outcome_cache = {}

    @classmethod
    def from_dict(cls, data):
        """Build a work order from its JSON-compatible mapping.

        Top-level keys are ``handlers``, ``processors``, ``records``,
        ``events``, ``logger_handlers``, ``tasks``, ``intervals``,
        ``attachments``, ``tag_key``, and ``base_extra``.  See
        :mod:`logbook.audit` documentation for the shapes.
        """
        handlers = {
            str(name): HandlerSpec(
                name=str(name),
                kind=spec.get("kind", _SINK),
                level=spec.get("level", NOTSET),
                filter_tag=spec.get("filter_tag"),
                bubble=spec.get("bubble", False),
            )
            for name, spec in data.get("handlers", {}).items()
        }
        processors = {
            str(name): ProcessorSpec(
                name=str(name),
                key=str(spec.get("key", "tag")),
                op=spec.get("op", "set"),
                value=spec.get("value", ""),
            )
            for name, spec in data.get("processors", {}).items()
        }
        events = [
            Event(
                seq=int(spec["seq"]),
                action=spec["action"],
                scope=spec.get("scope"),
                name=(
                    spec.get("handler")
                    if spec.get("handler") is not None
                    else spec.get("processor")
                ),
                task=_task_name(spec.get("task")),
                parent=_task_name(spec.get("parent")),
            )
            for spec in data.get("events", ())
        ]
        for spec in data.get("attachments", ()):
            events.append(
                Event(
                    seq=int(spec["seq"]),
                    action=_PUSH,
                    scope=spec.get("scope", _CONTEXT),
                    name=spec["name"],
                    task=_task_name(spec.get("task")),
                )
            )
        for spec in data.get("tasks", ()):
            copy_seq = spec.get("copy_seq", spec.get("copy_at"))
            if copy_seq is None:
                continue
            events.append(
                Event(
                    seq=int(copy_seq),
                    action=_COPY,
                    task=str(spec["name"]),
                    parent=_task_name(spec.get("parent")),
                )
            )
        records = [
            Record(
                number=str(spec["number"]),
                seq=int(spec["seq"]),
                level=spec["level"],
                task=_task_name(spec.get("task")),
                extra=_extra_items(spec.get("extra")),
            )
            for spec in data.get("records", ())
        ]
        records.extend(cls._interval_records(data.get("intervals", ())))
        logger_handlers = data.get("logger_handlers")
        if logger_handlers is None:
            logger_handlers = data.get("logger", {}).get("handlers", ())
        return cls(
            handlers,
            processors,
            records,
            events,
            logger_handlers,
            tag_key=data.get("tag_key", "tag"),
            base_extra=data.get("base_extra"),
        )

    @staticmethod
    def _interval_records(intervals):
        """Expand compact intervals of consecutive original numbers.

        An interval names ``numbers`` (a list) or ``start``/``end`` with an
        optional ``prefix``.  ``seq`` is the sequence of the first record,
        ``step`` defaults to 1, and every record shares the interval's task,
        level, and extra.
        """
        records = []
        for interval in intervals:
            if "numbers" in interval:
                numbers = [str(number) for number in interval["numbers"]]
            else:
                prefix = interval.get("prefix", "")
                first = int(interval["start"])
                last = int(interval["end"])
                numbers = [f"{prefix}{number}" for number in range(first, last + 1)]
            step = int(interval.get("step", 1))
            start_seq = int(interval["seq"])
            for offset, number in enumerate(numbers):
                records.append(
                    Record(
                        number=number,
                        seq=start_seq + offset * step,
                        level=interval["level"],
                        task=_task_name(interval.get("task")),
                        extra=_extra_items(interval.get("extra")),
                    )
                )
        return records

    def merged_handlers(self, application, context):
        """Merge application and task context handlers by push order."""
        key = (application, context)
        try:
            return self._merged_handler_cache[key]
        except KeyError:
            merged = tuple(
                sorted(application + context, key=lambda entry: entry.seq, reverse=True)
            )
            self._merged_handler_cache[key] = merged
            return merged

    def merged_processors(self, application, context):
        """Merge application and task context processors by push order."""
        key = (application, context)
        try:
            return self._merged_processor_cache[key]
        except KeyError:
            merged = tuple(
                sorted(application + context, key=lambda entry: entry.seq, reverse=True)
            )
            self._merged_processor_cache[key] = merged
            return merged

    def dispatch(self, logger_handlers, handlers, processors, extra):
        """Return a cached dispatch outcome for one snapshot and log call.

        The cache key is the whole resolved state plus the raw extra.  That
        is what lets a long interval of identical stateless records share one
        replay instead of rerunning the handler chain per original number.
        """
        key = (logger_handlers, handlers, processors, extra)
        try:
            return self._outcome_cache[key]
        except KeyError:
            outcome = self._dispatch(*key)
            self._outcome_cache[key] = outcome
            return outcome

    def _dispatch(self, logger_handlers, handlers, processors, extra):
        level, raw_extra = extra
        current = dict(self.base_extra)
        current.update(raw_extra)
        raw_tag = current.get(self.tag_key, "")

        names = [
            candidate if isinstance(candidate, str) else candidate.name
            for candidate in [*logger_handlers, *handlers]
        ]
        deliveries = []
        processor_names = []
        decisions = []
        processed = False
        stop_handler = None
        stop_reason = None
        tag = raw_tag

        for index, name in enumerate(names):
            handler = self.handlers[name]
            if level < handler.level:
                decisions.append(
                    Decision(name, index, level, tag, "below-level", None, False)
                )
                continue

            # A plain blackhole stops before heavy initialization, so no
            # processor can have run for this record yet.
            if handler.kind == _NULL and handler.filter_tag is None:
                decisions.append(
                    Decision(name, index, level, tag, "stopped", "blackhole", False)
                )
                stop_handler = name
                stop_reason = "blackhole"
                break

            just_processed = False
            if not processed:
                for entry in processors:
                    self.processors[entry.name].apply(current)
                    processor_names.append(entry.name)
                processed = True
                just_processed = True
                tag = current.get(self.tag_key, "")

            if handler.filter_tag is not None and str(tag) != str(handler.filter_tag):
                decisions.append(
                    Decision(
                        name,
                        index,
                        level,
                        tag,
                        "filter-rejected",
                        "filter-rejected",
                        just_processed,
                    )
                )
                continue

            if handler.kind == _NULL:
                decisions.append(
                    Decision(
                        name, index, level, tag, "stopped", "blackhole", just_processed
                    )
                )
                stop_handler = name
                stop_reason = "blackhole"
                break

            deliveries.append((name, tag, index))
            if not handler.bubble:
                decisions.append(
                    Decision(
                        name,
                        index,
                        level,
                        tag,
                        "stopped",
                        "non-bubbling",
                        just_processed,
                    )
                )
                stop_handler = name
                stop_reason = "non-bubbling"
                break
            decisions.append(
                Decision(name, index, level, tag, "delivered", None, just_processed)
            )

        decisions.extend(
            Decision(name, index, level, tag, "not-reached", None, False)
            for index, name in enumerate(names[len(decisions) :], len(decisions))
        )

        return Outcome(
            deliveries=tuple(deliveries),
            processors=tuple(processor_names),
            processed=processed,
            final_tag=current.get(self.tag_key, tag),
            stop_handler=stop_handler,
            stop_reason=stop_reason,
            decisions=tuple(decisions),
        )

    def audit(self):
        """Replay events and records in their actual total order."""
        events = sorted(self.events, key=lambda event: event.seq)
        records = sorted(self.records, key=lambda record: record.seq)

        application_handlers = ()
        application_processors = ()
        contexts = {None: ()}
        context_processors = {None: ()}
        logger_handlers = self.logger_handlers

        results = []
        event_index = 0
        for record in records:
            while event_index < len(events) and events[event_index].seq < record.seq:
                (
                    application_handlers,
                    application_processors,
                    contexts,
                    context_processors,
                    logger_handlers,
                ) = self._apply_event(
                    events[event_index],
                    application_handlers,
                    application_processors,
                    contexts,
                    context_processors,
                    logger_handlers,
                )
                event_index += 1

            if record.task not in contexts:
                raise ValueError(f"record uses unknown task {record.task!r}")
            extra = (_level(record.level), record.extra)
            outcome = self.dispatch(
                logger_handlers,
                self.merged_handlers(application_handlers, contexts[record.task]),
                self.merged_processors(
                    application_processors, context_processors[record.task]
                ),
                extra,
            )
            results.append(
                RecordResult(
                    number=record.number,
                    task=record.task,
                    level=_level(record.level),
                    raw_tag=record.raw_tag(self.tag_key),
                    tag=outcome.final_tag,
                    deliveries=tuple(
                        Delivery(name, tag, index)
                        for name, tag, index in outcome.deliveries
                    ),
                    processors=outcome.processors,
                    stopped_before_processing=not outcome.processed,
                    stop_handler=outcome.stop_handler,
                    stop_reason=outcome.stop_reason,
                    decisions=outcome.decisions,
                )
            )

        # Apply the remaining events so an invalid work order is rejected even
        # when the last records precede the last removals.
        while event_index < len(events):
            (
                application_handlers,
                application_processors,
                contexts,
                context_processors,
                logger_handlers,
            ) = self._apply_event(
                events[event_index],
                application_handlers,
                application_processors,
                contexts,
                context_processors,
                logger_handlers,
            )
            event_index += 1

        return AuditReport(results)

    def _apply_event(
        self,
        event,
        application_handlers,
        application_processors,
        contexts,
        context_processors,
        logger_handlers,
    ):
        if event.action == _COPY:
            if event.task is None:
                raise ValueError("a copy event needs a target task")
            contexts[event.task] = contexts.get(event.parent, ())
            context_processors[event.task] = context_processors.get(event.parent, ())
            return (
                application_handlers,
                application_processors,
                contexts,
                context_processors,
                logger_handlers,
            )

        if event.action not in (_PUSH, _POP):
            raise ValueError(f"unknown event action {event.action!r}")
        if event.name not in self.handlers and event.name not in self.processors:
            raise ValueError(f"unknown handler or processor {event.name!r}")

        is_processor = event.name in self.processors
        if event.scope == _LOGGER:
            if is_processor:
                raise ValueError("processors cannot attach to a logger")
            logger_handlers = self._stack_event(event, logger_handlers, kind="logger")
        elif event.scope == _APP:
            if is_processor:
                application_processors = self._stack_event(
                    event, application_processors, kind="stack"
                )
            else:
                application_handlers = self._stack_event(
                    event, application_handlers, kind="stack"
                )
        elif event.scope == _CONTEXT:
            target = context_processors if is_processor else contexts
            target[event.task] = self._stack_event(
                event, target.get(event.task, ()), kind="stack"
            )
        else:
            raise ValueError(f"unknown event scope {event.scope!r}")
        return (
            application_handlers,
            application_processors,
            contexts,
            context_processors,
            logger_handlers,
        )

    @staticmethod
    def _stack_event(event, stack, *, kind):
        if kind == "logger":
            if event.action == _PUSH:
                return (*tuple(stack), event.name)
            for index in range(len(stack) - 1, -1, -1):
                if stack[index] == event.name:
                    return tuple(stack[:index]) + tuple(stack[index + 1 :])
            raise ValueError(f"handler {event.name!r} is not attached to logger")

        if event.action == _PUSH:
            return (*tuple(stack), StackEntry(event.seq, event.name))
        if not stack or stack[-1].name != event.name:
            raise ValueError(
                f"pop of {event.name!r} does not match the top of the stack"
            )
        return tuple(stack[:-1])


def audit_shift(data):
    """Replay a JSON-compatible work order and return an :class:`AuditReport`."""
    return WorkOrder.from_dict(data).audit()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m logbook.audit",
        description="Replay archived Logbook work orders offline.",
    )
    parser.add_argument("work_order", help="path to the work-order JSON file")
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation for the report (default: 2)",
    )
    args = parser.parse_args(argv)

    with open(args.work_order, encoding="utf-8") as file:
        data = json.load(file)
    report = audit_shift(data)
    json.dump(report.as_dict(), sys.stdout, indent=args.indent, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
