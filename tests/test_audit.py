import pytest

import logbook
from logbook.audit import Event, HandlerSpec, Record, WorkOrder, audit_shift

SMALL_ORDER = {
    "handlers": {
        "T": {
            "kind": "sink",
            "level": "WARNING",
            "filter_tag": "review",
            "bubble": True,
        },
        "S": {"kind": "sink", "level": "INFO"},
        "G": {"kind": "null", "level": "INFO"},
        "G2": {"kind": "null", "level": "INFO", "filter_tag": "other"},
    },
    "processors": {"P": {"key": "tag", "op": "set", "value": "review"}},
    "logger_handlers": ["T"],
    "events": [
        {"seq": 1, "action": "push", "scope": "context", "processor": "P"},
        {"seq": 2, "action": "push", "scope": "context", "handler": "S"},
        {"seq": 3, "action": "copy", "task": "child", "parent": None},
        {"seq": 4, "action": "pop", "scope": "context", "handler": "S"},
        {"seq": 5, "action": "pop", "scope": "context", "processor": "P"},
        {"seq": 6, "action": "push", "scope": "application", "handler": "G"},
        {"seq": 10, "action": "pop", "scope": "application", "handler": "G"},
        {"seq": 20, "action": "push", "scope": "application", "handler": "G2"},
    ],
    "records": [
        {"number": "c1", "seq": 7, "level": "INFO", "task": "child"},
        {"number": "c2", "seq": 8, "level": "WARNING", "task": "child"},
        {"number": "c3", "seq": 11, "level": "INFO", "task": "child"},
        {"number": "c4", "seq": 12, "level": "WARNING", "task": "child"},
        {"number": "c5", "seq": 21, "level": "INFO", "task": "child"},
        {"number": "c6", "seq": 22, "level": "WARNING", "task": "child"},
    ],
}


def small_report():
    return audit_shift(SMALL_ORDER)


def test_small_order_records_and_tags():
    report = small_report()
    expected = {
        "c1": ([], (), True, "G", "blackhole"),
        "c2": ([("T", "review")], ("P",), False, "G", "blackhole"),
        "c3": ([("S", "review")], ("P",), False, "S", "non-bubbling"),
        "c4": (
            [("T", "review"), ("S", "review")],
            ("P",),
            False,
            "S",
            "non-bubbling",
        ),
        "c5": ([("S", "review")], ("P",), False, "S", "non-bubbling"),
        "c6": (
            [("T", "review"), ("S", "review")],
            ("P",),
            False,
            "S",
            "non-bubbling",
        ),
    }
    assert {
        result.number: (
            [(delivery.handler, delivery.tag) for delivery in result.deliveries],
            result.processors,
            result.stopped_before_processing,
            result.stop_handler,
            result.stop_reason,
        )
        for result in report.results
    } == expected
    assert report.result("c1").processors == ()


def test_small_order_summary_names_stopping_handlers():
    summary = small_report().summary()
    assert summary["records"] == 6
    assert summary["sinks"] == {"T": 3, "S": 4}
    assert summary["never_processed"] == ["c1"]
    assert summary["stops"] == [
        {"handler": "G", "reason": "blackhole", "count": 2},
        {"handler": "S", "reason": "non-bubbling", "count": 4},
    ]
    assert summary["sink_tags"] == [
        {"handler": "S", "tag": "review", "count": 4},
        {"handler": "T", "tag": "review", "count": 3},
    ]


def test_sink_never_sees_raw_tag_when_processing_started():
    # S is reached only after P; the delivery carries the processed tag.
    report = small_report()
    assert report.result("c3").raw_tag == ""
    assert report.result("c3").tag == "review"
    assert report.result("c3").deliveries[0].tag == "review"


def test_filtered_null_does_not_stop_before_processing():
    data = {
        "handlers": {
            "S": {"kind": "sink", "level": "INFO"},
            "G": {"kind": "null", "level": "INFO", "filter_tag": "other"},
        },
        "processors": {"P": {"key": "tag", "op": "set", "value": "review"}},
        "events": [
            {"seq": 1, "action": "push", "scope": "context", "processor": "P"},
            {"seq": 2, "action": "push", "scope": "context", "handler": "S"},
            {"seq": 3, "action": "push", "scope": "application", "handler": "G"},
        ],
        "records": [{"number": "r1", "seq": 4, "level": "INFO"}],
    }
    result = audit_shift(data).result("r1")
    assert result.processors == ("P",)
    assert [delivery.handler for delivery in result.deliveries] == ["S"]
    assert not result.stopped_before_processing
    assert result.stop_handler == "S"
    assert result.stop_reason == "non-bubbling"


def test_filtered_null_can_stop_after_processing():
    data = {
        "handlers": {
            "S": {"kind": "sink", "level": "INFO", "bubble": True},
            "G": {"kind": "null", "level": "INFO", "filter_tag": "review"},
        },
        "processors": {"P": {"key": "tag", "op": "set", "value": "review"}},
        "events": [
            {"seq": 1, "action": "push", "scope": "context", "processor": "P"},
            {"seq": 2, "action": "push", "scope": "application", "handler": "G"},
            {"seq": 3, "action": "push", "scope": "context", "handler": "S"},
        ],
        "records": [{"number": "r1", "seq": 4, "level": "INFO"}],
    }
    result = audit_shift(data).result("r1")
    assert result.processors == ("P",)
    assert [delivery.handler for delivery in result.deliveries] == ["S"]
    assert not result.stopped_before_processing
    assert result.stop_handler == "G"
    assert result.stop_reason == "blackhole"


def test_filtered_null_after_processing_cannot_roll_back():
    # G fails its filter after P ran, so processing stays started even though
    # G is not reached as a stopping handler.
    data = {
        "handlers": {
            "G": {"kind": "null", "level": "INFO", "filter_tag": "other"},
            "S": {"kind": "sink", "level": "INFO"},
        },
        "processors": {"P": {"key": "tag", "op": "set", "value": "review"}},
        "events": [
            {"seq": 1, "action": "push", "scope": "context", "processor": "P"},
            {"seq": 2, "action": "push", "scope": "context", "handler": "S"},
            {"seq": 3, "action": "push", "scope": "application", "handler": "G"},
        ],
        "records": [{"number": "r1", "seq": 4, "level": "INFO"}],
    }
    result = audit_shift(data).result("r1")
    assert result.processors == ("P",)
    assert [(d.handler, d.tag) for d in result.deliveries] == [("S", "review")]
    assert not result.stopped_before_processing
    assert result.stop_handler == "S"
    assert [d.outcome for d in result.decisions] == [
        "filter-rejected",
        "stopped",
    ]


def test_processor_append_and_constant():
    data = {
        "handlers": {
            "S": {"kind": "sink", "level": "INFO"},
        },
        "processors": {
            "A": {"op": "append", "value": "x"},
            "B": {"op": "set", "value": "review"},
        },
        "events": [
            {"seq": 1, "action": "push", "scope": "context", "processor": "A"},
            {"seq": 2, "action": "push", "scope": "context", "processor": "B"},
            {"seq": 3, "action": "push", "scope": "context", "handler": "S"},
        ],
        "records": [
            {"number": "r1", "seq": 4, "level": "INFO", "extra": {"tag": "base-"}}
        ],
    }
    result = audit_shift(data).result("r1")
    assert result.raw_tag == "base-"
    assert result.tag == "reviewx"
    assert result.processors == ("B", "A")


def test_records_before_only_share_context_snapshot():
    report = small_report()
    assert report.result("c2").tag == "review"


def test_pop_must_match_top():
    work_order = WorkOrder(
        handlers={"A": HandlerSpec("A"), "B": HandlerSpec("B")},
        processors={},
        records=[
            Record("r1", 4, "INFO"),
        ],
        events=[
            Event(1, "push", "context", "A"),
            Event(2, "push", "context", "B"),
            Event(3, "pop", "context", "A"),
        ],
    )
    with pytest.raises(ValueError, match="does not match the top"):
        work_order.audit()


def test_interval_expansion():
    data = {
        "handlers": {"S": {"kind": "sink", "level": "INFO"}},
        "events": [],
        "intervals": [
            {
                "prefix": "r",
                "start": 10,
                "end": 12,
                "seq": 100,
                "level": "INFO",
            }
        ],
    }
    report = audit_shift(data)
    assert [result.number for result in report.results] == ["r10", "r11", "r12"]


def test_intervals_share_dispatch_outcome():
    order = WorkOrder.from_dict(
        {
            "handlers": {
                "S": {"kind": "sink", "level": "INFO"},
                "T": {
                    "kind": "sink",
                    "level": "WARNING",
                    "filter_tag": "review",
                    "bubble": True,
                },
            },
            "events": [
                {"seq": 1, "action": "push", "scope": "context", "processor": "P"},
                {"seq": 2, "action": "push", "scope": "context", "handler": "S"},
            ],
            "processors": {"P": {"key": "tag", "op": "set", "value": "review"}},
            "intervals": [
                {"start": 1, "end": 20, "seq": 3, "level": "INFO"},
            ],
        }
    )
    report = order.audit()
    assert len(report.results) == 20
    assert [result.number for result in report.results] == [
        str(number) for number in range(1, 21)
    ]
    first = report.results[0]
    assert [(delivery.handler, delivery.tag) for delivery in first.deliveries] == [
        ("S", "review")
    ]
    assert all(
        [(delivery.handler, delivery.tag) for delivery in result.deliveries]
        == [("S", "review")]
        for result in report.results
    )


class _Sink(logbook.Handler):
    def __init__(self, name, **kwargs):
        super().__init__(**kwargs)
        self.name = name
        self.got = []

    def emit(self, record):
        self.got.append((record.level_name, record.extra.get("tag")))


def test_replay_matches_real_logbook_small_order():
    from contextvars import copy_context

    T = _Sink(
        "T",
        level=logbook.WARNING,
        filter=lambda record, handler: record.extra.get("tag") == "review",
        bubble=True,
    )
    S = _Sink("S", level=logbook.INFO)
    logger = logbook.Logger("replay")
    logger.handlers.append(T)

    P = logbook.Processor(lambda record: record.extra.__setitem__("tag", "review"))
    P.push_context()
    S.push_context()
    child_context = copy_context()
    P.pop_context()
    S.pop_context()

    G = logbook.NullHandler(level=logbook.INFO)
    G.push_application()

    def log(level):
        logger.log(level, "record")

    child_context.run(log, logbook.INFO)
    child_context.run(log, logbook.WARNING)
    assert T.got == [("WARNING", "review")]
    assert S.got == []

    G.pop_application()
    child_context.run(log, logbook.INFO)
    child_context.run(log, logbook.WARNING)
    assert T.got == [("WARNING", "review"), ("WARNING", "review")]
    assert S.got == [("INFO", "review"), ("WARNING", "review")]

    G2 = logbook.NullHandler(level=logbook.INFO, filter=lambda record, handler: False)
    G2.push_application()
    child_context.run(log, logbook.INFO)
    child_context.run(log, logbook.WARNING)
    assert S.got == [
        ("INFO", "review"),
        ("WARNING", "review"),
        ("INFO", "review"),
        ("WARNING", "review"),
    ]

    report = small_report()
    assert [
        (result.number, result.level, [d.handler for d in result.deliveries])
        for result in report.results
    ] == [
        ("c1", logbook.INFO, []),
        ("c2", logbook.WARNING, ["T"]),
        ("c3", logbook.INFO, ["S"]),
        ("c4", logbook.WARNING, ["T", "S"]),
        ("c5", logbook.INFO, ["S"]),
        ("c6", logbook.WARNING, ["T", "S"]),
    ]


def test_report_as_dict_is_json_ready():
    import json

    report = small_report()
    payload = report.as_dict()
    json.dumps(payload)
    assert payload["records"][0]["stop_reason"] == "blackhole"
