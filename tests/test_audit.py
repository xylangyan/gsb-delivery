# coding:utf-8
"""Tests for the optional on_predicate audit trail."""

import asyncio
import threading

import pytest

import backoff


def _predicate(value):
    return True


def _record(log):
    assert len(log) == 1
    return log[0]


def test_sync_snapshots_handlers_and_final_value():
    log = backoff.AuditLog()
    seen = []
    giveups = []

    def first(details):
        seen.append(("first", list(details["value"])))
        details["value"].append(2)

    def second(details):
        seen.append(("second", list(details["value"])))

    state = {"calls": 0, "manifest": [1]}

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        on_backoff=[first, second],
        on_giveup=giveups.append,
        logger=None,
        audit=log,
    )
    def fetch():
        state["calls"] += 1
        if state["calls"] == 2:
            state["manifest"].append(3)
        return state["manifest"]

    assert fetch() == [1, 2, 3]
    assert seen == [("first", [1]), ("second", [1, 2])]
    assert "value" not in giveups[0]

    record = _record(log)
    assert record.outcome == "returned"
    assert record.reason == "wait-exhausted"
    assert record.tries == 2
    assert [attempt.value for attempt in record.attempts] == [[1], [1, 2, 3]]
    assert record.attempts[0].value == [1]
    assert record.result.value == [1, 2, 3]

    first_event, second_event, giveup_event = record.handlers
    assert first_event.kind == "on_backoff"
    assert first_event.entry.value["value"] == [1]
    assert first_event.exit.value["value"] == [1, 2]
    assert second_event.entry.value["value"] == [1, 2]
    assert giveup_event.kind == "on_giveup"
    assert "value" not in giveup_event.entry.value
    assert giveup_event.value() is not None


def test_sync_giveup_actual_fields_and_final_value():
    log = backoff.AuditLog()
    captured = []
    seen = []

    def first(details):
        details["value"].append(2)

    def giveup(details):
        captured.append(dict(details))

    state = {"calls": 0, "manifest": [1]}

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        on_backoff=first,
        on_giveup=giveup,
        logger=None,
        audit=log,
    )
    def fetch():
        state["calls"] += 1
        if state["calls"] == 2:
            state["manifest"].append(3)
        return state["manifest"]

    assert fetch() == [1, 2, 3]

    record = _record(log)
    giveup_event = record.handlers[-1]
    assert giveup_event.kind == "on_giveup"
    assert "value" not in giveup_event.entry.value
    assert "value" not in captured[0]
    assert record.result.value == [1, 2, 3]
    assert record.attempts[0].value == [1]


@pytest.mark.asyncio
async def test_async_giveup_actual_fields_and_final_value():
    log = backoff.AuditLog()
    captured = []

    async def giveup(details):
        captured.append(dict(details))

    async def first(details):
        details["value"].append(2)

    state = {"calls": 0, "manifest": [1]}

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        on_backoff=[first],
        on_giveup=giveup,
        logger=None,
        audit=log,
    )
    async def fetch():
        state["calls"] += 1
        if state["calls"] == 2:
            state["manifest"].append(3)
        return state["manifest"]

    assert await fetch() == [1, 2, 3]

    record = _record(log)
    giveup_event = record.handlers[-1]
    assert giveup_event.kind == "on_giveup"
    assert "value" in giveup_event.entry.value
    assert giveup_event.entry.value["value"] == [1, 2, 3]
    assert "value" in captured[0]
    assert record.result.value == [1, 2, 3]
    assert record.attempts[0].value == [1]


@pytest.mark.asyncio
async def test_async_cancel_inside_handler():
    log = backoff.AuditLog()
    entered = asyncio.Event()
    release = asyncio.Event()
    second_called = []
    calls = []

    async def first(details):
        details["value"].append(2)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            raise

    async def second(details):
        second_called.append(True)

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        on_backoff=[first, second],
        logger=None,
        audit=log,
    )
    async def fetch():
        calls.append(True)
        return [1]

    task = asyncio.create_task(fetch())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = _record(log)
    assert record.outcome == "cancelled"
    assert not second_called
    assert len(calls) == 1
    assert len(record.handlers) == 1
    event = record.handlers[0]
    assert event.kind == "on_backoff"
    assert event.status == "cancelled"
    assert event.entry.value["value"] == [1]
    assert record.stopped_at == "on_backoff[0]"
    assert record.reason == "handler-cancelled"
    assert record.result is None
    assert record.attempts == [record.attempts[0]]


def test_callback_can_reeneter_an_independent_call():
    log = backoff.AuditLog()
    inner_calls = []
    outer_calls = []

    @backoff.on_predicate(
        backoff.constant,
        predicate=lambda value: value < 2,
        jitter=None,
        interval=[0],
        on_backoff=lambda details: inner(),
        logger=None,
        audit=log,
    )
    def outer():
        outer_calls.append(True)
        return 0

    @backoff.on_predicate(
        backoff.constant,
        predicate=lambda value: value < 1,
        jitter=None,
        interval=[0],
        logger=None,
    )
    def inner():
        inner_calls.append(True)
        return 0

    assert outer() == 0
    assert outer_calls == [True, True]
    assert inner_calls == [True, True]
    assert len(log) == 1
    assert len(log[0].handlers) == 1


@pytest.mark.asyncio
async def test_two_async_calls_have_separate_receipts():
    log = backoff.AuditLog()
    gate = asyncio.Event()

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        logger=None,
        audit=log,
    )
    async def fetch(value):
        await gate.wait()
        return value

    first = asyncio.create_task(fetch([1]))
    second = asyncio.create_task(fetch([2]))
    gate.set()
    results = await asyncio.gather(first, second)
    assert len(log) == 2
    assert sorted(record.result.value[0] for record in log) == [1, 2]
    assert results == [[1], [2]]


def test_sharing_queries_use_original_identity():
    log = backoff.AuditLog()
    shared = [1, 2]
    decoy = [1, 2]

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        return {"current": shared, "again": shared, "copy": decoy}

    value = fetch()
    assert value["current"] is shared
    record = _record(log)
    observation = record.attempts[0]

    assert log.shares((observation, ("current",)), (observation, ("again",)))
    assert not log.shares((observation, ("current",)), (observation, ("copy",)))

    reopened = record.reopen()
    assert reopened["current"] == [1, 2]
    reopened["current"].append(3)
    assert reopened["again"] == [1, 2, 3]

    assert record.reopen()["current"] == [1, 2]
    assert observation.reopen() == {
        "current": [1, 2], "again": [1, 2], "copy": [1, 2]
    }


def test_cross_observation_identity_and_isolated_replay():
    log = backoff.AuditLog()
    shared = [1]
    decoy = [1]

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=2,
        logger=None,
        audit=log,
    )
    def fetch():
        return {"one": shared, "two": shared, "copy": decoy}

    fetch()
    record = _record(log)
    assert len(record.attempts) == 2

    assert log.shares((record.attempts[0], ("one",)),
                      (record.attempts[1], ("two",)))
    assert not log.shares((record.attempts[0], ("one",)),
                          (record.attempts[0], ("copy",)))

    first_replay = record.attempts[0].reopen()
    first_replay["one"].append(2)
    assert first_replay["two"] == [1, 2]
    assert record.attempts[0].reopen()["one"] == [1]
    assert record.attempts[1].reopen()["one"] == [1]


def test_handoff_permissioned_paths():
    log = backoff.AuditLog()
    shared = {"detail": [7]}
    decoy = {"detail": [7]}

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        return {"current": shared, "again": shared, "copy": decoy}

    fetch()
    record = _record(log)
    observation = record.attempts[0]

    handover = observation.handoff(allow=[
        ("current", "detail"),
        ("again", "detail"),
    ])
    assert handover.value == {"current": {"detail": [7]},
                             "again": {"detail": [7]}}
    assert handover.shares(("current", "detail"), ("again", "detail"))
    assert handover.original_shares(("current", "detail"),
                                    ("again", "detail"))

    assert not handover.has(("copy", "detail"))

    reopened = handover.reopen()
    reopened["current"]["detail"].append(8)
    assert reopened["again"]["detail"] == [7, 8]
    assert handover.reopen(("current", "detail")) == [7, 8]
    assert record.attempts[0].reopen()["current"]["detail"] == [7]

    other = observation.handoff(allow=[
        ("current", "detail"),
        ("again", "detail"),
    ])
    assert other.reopen() == {"current": {"detail": [7]},
                             "again": {"detail": [7]}}


def test_handoff_same_value_originals_are_not_merged():
    log = backoff.AuditLog()
    left = [1]
    right = [1]

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        return {"left": left, "right": right}

    fetch()
    record = _record(log)
    handover = record.attempts[0].handoff()
    assert not handover.original_shares(("left",), ("right",))
    assert handover.original_shares(("left",), ("left",))


def test_handoff_copy_denies_cell_and_keeps_detail_sharing():
    log = backoff.AuditLog()
    shared = {"count": 1, "collation": "review", "detail": [7]}
    decoy = {"count": 1, "collation": "review", "detail": [7]}

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        return {"current": shared, "again": shared,
                "check": shared, "copy": decoy}

    fetch()
    record = _record(log)
    observation = record.attempts[0]
    handover = observation.handoff(deny=[("current", "collation")])

    assert handover.value["current"] == {"count": 1, "detail": [7]}
    assert handover.value["copy"] == {
        "count": 1, "collation": "review", "detail": [7]
    }
    assert handover.value["again"] == shared
    assert handover.value["check"] == shared

    assert handover.original_shares(("again", "detail"), ("check", "detail"))
    assert not handover.original_shares(("copy", "detail"), ("again", "detail"))

    reopened = handover.reopen()
    reopened["current"]["detail"].append(8)
    assert reopened["again"]["detail"] == [7, 8]
    assert reopened["check"]["detail"] == [7, 8]
    assert reopened["copy"]["detail"] == [7]
    assert handover.reopen(("current", "detail")) == [7, 8]
    assert record.attempts[0].reopen()["current"]["detail"] == [7]


def test_handoff_does_not_mutate_archive_or_other_copies():
    log = backoff.AuditLog()
    shared = [1, 2]

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        return {"current": shared, "again": shared}

    fetch()
    record = _record(log)
    first = record.attempts[0].handoff(name="first")
    first.reopen()["current"].append(3)

    assert first.value == {"current": [1, 2], "again": [1, 2]}
    assert record.attempts[0].reopen() == {"current": [1, 2], "again": [1, 2]}

    second = record.attempts[0].handoff(name="second")
    assert second.value == {"current": [1, 2], "again": [1, 2]}


def test_handoff_denies_one_cell_but_keeps_detail_identity():
    log = backoff.AuditLog()
    shared = [{"count": 1, "collation": "review", "detail": [7]}]
    decoy = [{"count": 1, "collation": "review", "detail": [7]}]

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        return {
            "current": shared,
            "again": shared,
            "check": shared,
            "copy": decoy,
        }

    fetch()
    observation = _record(log).attempts[0]
    handover = observation.handoff(deny=[("current", 0, "collation")])

    assert handover.value["current"] == [{"count": 1, "detail": [7]}]
    assert handover.value["again"] == shared
    assert handover.value["check"] == shared
    assert handover.value["copy"] == decoy

    assert not handover.shares(("current",), ("again",))
    assert not handover.shares(("current", 0), ("again", 0))
    assert handover.shares(("current", 0, "detail"), ("again", 0, "detail"))
    assert handover.shares(("again",), ("check",))
    assert not handover.shares(("copy", 0, "detail"), ("again", 0, "detail"))

    reopened = handover.reopen()
    assert reopened["current"] is not reopened["again"]
    assert reopened["current"][0] is not reopened["again"][0]
    assert reopened["current"][0]["detail"] is reopened["again"][0]["detail"]
    assert reopened["again"] is reopened["check"]
    assert reopened["copy"][0]["detail"] is not reopened["again"][0]["detail"]

    reopened["current"][0]["detail"].append(8)
    assert handover.reopen()["current"][0]["detail"] == [7, 8]
    assert handover.reopen()["again"][0]["detail"] == [7, 8]
    assert handover.reopen()["check"][0]["detail"] == [7, 8]
    assert handover.reopen()["copy"][0]["detail"] == [7]
    assert observation.reopen()["current"][0]["detail"] == [7]
    assert observation.reopen()["copy"][0]["detail"] == [7]

    other_view = observation.handoff(deny=[("current", 0, "collation")])
    assert other_view.reopen()["copy"][0]["detail"] == [7]


def test_cancel_receipt_handoff_reports_outer_stop():
    log = backoff.AuditLog()
    gate = threading.Event()
    entered = threading.Event()
    calls = []
    errors = []

    def first(details):
        details["value"].append(2)
        entered.set()
        gate.wait()
        raise RuntimeError("cancelled by caller")

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        on_backoff=[first],
        logger=None,
        audit=log,
    )
    def fetch():
        calls.append(True)
        return [1]

    def run():
        try:
            fetch()
        except RuntimeError as error:
            errors.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    entered.wait()
    gate.set()
    worker.join()

    record = _record(log)
    assert len(calls) == 1
    assert len(errors) == 1
    assert record.outcome == "raised"
    assert record.stopped_at == "on_backoff[0]"
    assert record.reason == "handler-raised"
    handover = record.handoff()
    assert handover.value["outcome"] == "raised"
    assert handover.value["stopped_at"] == "on_backoff[0]"
    assert handover.value["tries"] == 1


def test_no_audit_keeps_original_callback_behavior():
    seen = []

    def handler(details):
        seen.append(details["value"])

    @backoff.on_predicate(
        backoff.constant,
        predicate=lambda value: len(value) < 2,
        jitter=None,
        interval=[0],
        on_backoff=handler,
        logger=None,
    )
    def fetch():
        return []

    fetch()
    assert seen == [[]]


@pytest.mark.asyncio
async def test_interleaved_calls_keep_origin_relationships():
    log = backoff.AuditLog()
    shared = [1]
    decoy = [1, 2]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def suspend(details):
        details["value"].append(2)
        entered.set()
        await release.wait()

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        interval=[0],
        on_backoff=[suspend],
        logger=None,
        audit=log,
    )
    async def fetch_a():
        return shared

    @backoff.on_predicate(
        backoff.constant,
        predicate=lambda value: len(value) == 2,
        jitter=None,
        interval=[0],
        logger=None,
        audit=log,
    )
    async def fetch_b():
        return {"current": shared, "again": shared, "copy": decoy}

    task = asyncio.create_task(fetch_a())
    await entered.wait()
    result_b = await fetch_b()
    assert result_b["current"] is shared

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    record_a, record_b = log[0], log[1]
    assert record_a.outcome == "cancelled"
    assert record_a.attempts[0].value == [1]
    assert record_a.termination.value["boundary"]["value"] == [1, 2]

    assert record_b.outcome == "returned"
    fetch_b_observation = record_b.attempts[0]
    assert fetch_b_observation.value == {
        "current": [1, 2], "again": [1, 2], "copy": [1, 2],
    }
    assert fetch_b_observation.shares(("current",), ("again",))
    assert not fetch_b_observation.shares(("current",), ("copy",))

    replay = record_b.reopen()
    replay["current"].append(3)
    assert replay["again"] == [1, 2, 3]
    assert record_a.attempts[0].value == [1]
    assert record_b.attempts[0].value["current"] == [1, 2]


def test_cyclic_values_are_rejected():
    log = backoff.AuditLog()

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=log,
    )
    def fetch():
        value = []
        value.append(value)
        return value

    with pytest.raises(TypeError):
        fetch()


def test_audit_true_and_callback_forms():
    seen = []

    @backoff.on_predicate(
        backoff.constant,
        predicate=_predicate,
        jitter=None,
        max_tries=1,
        logger=None,
        audit=seen.append,
    )
    def fetch():
        return [1]

    fetch()
    assert len(seen) == 1
    assert seen[0].result.value == [1]
