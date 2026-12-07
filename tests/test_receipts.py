from __future__ import annotations

import asyncio
import collections.abc as c
import typing as t

import pytest

from blinker import ReceiptError
from blinker import Signal


class OrderedSet:
    """Minimal ordered stand-in for Signal.set_class."""

    def __init__(self, values: t.Iterable[t.Any] = ()) -> None:
        self._data: dict[t.Any, None] = dict.fromkeys(values)

    def add(self, value: t.Any) -> None:
        self._data[value] = None

    def discard(self, value: t.Any) -> None:
        self._data.pop(value, None)

    def copy(self) -> OrderedSet:
        return OrderedSet(self._data)

    def __or__(self, other: t.Any) -> OrderedSet:
        result = OrderedSet(self._data)

        for value in other:
            result.add(value)

        return result

    def __iter__(self) -> c.Iterator[t.Any]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __bool__(self) -> bool:
        return bool(self._data)


class WriteFailure(Exception):
    pass


def use_ordered_set(sig: Signal) -> None:
    """Install the ordered set class without weakening the public annotation."""
    sig.set_class = t.cast(type[set[t.Any]], OrderedSet)


def test_receipt_opened_in_drill_is_a_drill_order() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    with sig.muted():
        order = sig.receipt("D1")

    assert order.mode == "drill"
    assert order.drill is True
    # A drill order never writes, even once the drill that opened it has ended.
    assert order.send() == []
    assert hits == []


def test_explicit_drill_receipt_never_dispatches() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    order = sig.receipt("D1", muted=True)
    assert order.send() == []
    with sig.muted():
        assert order.send() == []
    assert hits == []


def test_real_receipt_dispatches_inside_a_live_drill() -> None:
    sig = Signal()
    nested: list[t.Any] = []

    def receiver(sender: t.Any, **kwargs: t.Any) -> int:
        # An ordinary publish from the real-order handler follows the live
        # drill rather than borrowing the real order's stamp.
        nested.append(sig.send("nested"))
        return 9

    sig.connect(receiver, weak=False)
    order = sig.receipt("D3", muted=False)

    assert order.mode == "real"
    with sig.muted():
        assert order.send() == [(receiver, 9)]

    assert nested == [[]]


def test_live_receipt_follows_the_executing_context() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    order = sig.receipt("D2")
    assert order.mode == "live"

    with sig.muted():
        assert order.send() == []
    assert hits == []

    assert order.send()
    assert hits == ["D2"]


def test_receipt_captures_sender_and_keyword_arguments() -> None:
    sig = Signal()
    seen: list[tuple[t.Any, dict[str, t.Any]]] = []
    sig.connect(lambda sender, **kw: seen.append((sender, kw)), weak=False)

    order = sig.receipt("article", item="sku-1", qty=3, muted=False)
    order.send()

    assert seen == [("article", {"item": "sku-1", "qty": 3})]


def test_two_receipts_with_same_article_are_distinct_orders() -> None:
    sig = Signal()
    first = sig.receipt("X", item=1)
    second = sig.receipt("X", item=1)

    assert first is not second
    assert first._registry is not second._registry


async def test_prepare_opens_an_asynchronous_order() -> None:
    sig = Signal()
    hits: list[t.Any] = []

    async def receiver(sender: t.Any, **kwargs: t.Any) -> str:
        hits.append(sender)
        return "async-ok"

    sig.connect(receiver, weak=False)

    drill_order = sig.prepare("drill", muted=True)
    assert drill_order.async_send is True
    assert await drill_order.send_async() == []
    assert hits == []

    real_order = sig.prepare("real", muted=False)
    assert await real_order.send_async() == [(receiver, "async-ok")]
    assert hits == ["real"]


async def test_async_receipt_supports_sync_wrapper() -> None:
    sig = Signal()
    hits: list[t.Any] = []

    def sync_receiver(sender: t.Any, **kwargs: t.Any) -> str:
        hits.append(sender)
        return "sync"

    sig.connect(sync_receiver, weak=False)

    def wrapper(func: c.Callable[..., t.Any]) -> c.Callable[..., t.Any]:
        async def inner(*args: t.Any, **kwargs: t.Any) -> t.Any:
            return func(*args, **kwargs)

        return inner

    order = sig.prepare("mixed", muted=False)
    assert await order.send_async(_sync_wrapper=wrapper) == [(sync_receiver, "sync")]
    assert hits == ["mixed"]


def test_resume_replays_only_failed_receiver() -> None:
    sig = Signal()
    use_ordered_set(sig)
    calls: list[str] = []

    def entry_a(sender: t.Any, **kwargs: t.Any) -> int:
        calls.append("a")
        return 9

    state = {"attempts": 0}

    def entry_b(sender: t.Any, **kwargs: t.Any) -> str:
        calls.append("b")
        state["attempts"] += 1

        if state["attempts"] == 1:
            raise WriteFailure("before write")

        return "b-real"

    sig.connect(entry_a, sender="D3", weak=False)
    sig.connect(entry_b, sender="D3", weak=False)

    order = sig.receipt("D3", muted=False)

    with pytest.raises(WriteFailure):
        order.send()

    # Only the values already produced are retained.
    assert order.results == [(entry_a, 9)]

    resumed = order.resume()
    assert resumed == [(entry_a, 9), (entry_b, "b-real")]
    assert calls == ["a", "b", "b"]


def test_completed_order_resumes_idempotently() -> None:
    sig = Signal()
    use_ordered_set(sig)
    calls: list[str] = []

    def receiver(sender: t.Any, **kwargs: t.Any) -> int:
        calls.append("x")
        return 1

    sig.connect(receiver, weak=False)
    order = sig.receipt("O", muted=False)

    assert order.send() == [(receiver, 1)]
    assert order.resume() == [(receiver, 1)]
    assert calls == ["x"]

    # A receiver connected after completion cannot take over the sealed order.
    def late_receiver(sender: t.Any, **kwargs: t.Any) -> int:
        calls.append("late")
        return 2

    sig.connect(late_receiver, weak=False)
    assert order.resume() == [(receiver, 1)]
    assert calls == ["x"]


def test_reconnected_successful_receiver_keeps_original_receipt() -> None:
    sig = Signal()
    use_ordered_set(sig)
    a_calls: list[t.Any] = []
    b_calls: list[t.Any] = []

    def entry_a(sender: t.Any, **kwargs: t.Any) -> int:
        a_calls.append(sender)
        return 9

    state = {"attempts": 0}

    def entry_b(sender: t.Any, **kwargs: t.Any) -> str:
        b_calls.append(sender)
        state["attempts"] += 1

        if state["attempts"] == 1:
            raise WriteFailure

        return "b-real"

    sig.connect(entry_a, sender="D3", weak=False)
    sig.connect(entry_b, sender="D3", weak=False)

    order = sig.receipt("D3", muted=False)

    with sig.muted():
        with pytest.raises(WriteFailure):
            order.send()

    # A already succeeded; replace its connection with a fresh registration.
    sig.disconnect(entry_a, sender="D3")
    sig.connect(entry_a, sender="D3", weak=False)

    with sig.muted():
        results = order.resume()

    assert results == [(entry_a, 9), (entry_b, "b-real")]
    assert a_calls == ["D3"]
    assert b_calls == ["D3", "D3"]


def test_reconnected_failed_receiver_cannot_take_over_order() -> None:
    sig = Signal()
    use_ordered_set(sig)

    def entry_a(sender: t.Any, **kwargs: t.Any) -> int:
        return 9

    def entry_b(sender: t.Any, **kwargs: t.Any) -> t.Any:
        raise WriteFailure

    sig.connect(entry_a, sender="D3", weak=False)
    sig.connect(entry_b, sender="D3", weak=False)

    order = sig.receipt("D3", muted=False)

    with pytest.raises(WriteFailure):
        order.send()

    # The old B registration is withdrawn before the order is reopened.
    sig.disconnect(entry_b, sender="D3")
    sig.connect(entry_b, sender="D3", weak=False)

    with pytest.raises(ReceiptError):
        order.resume()

    assert order.results == [(entry_a, 9)]


def test_removed_failed_receiver_is_a_stale_order() -> None:
    sig = Signal()
    use_ordered_set(sig)

    def entry_a(sender: t.Any, **kwargs: t.Any) -> int:
        return 9

    def entry_b(sender: t.Any, **kwargs: t.Any) -> t.Any:
        raise WriteFailure

    sig.connect(entry_a, sender="D3", weak=False)
    sig.connect(entry_b, sender="D3", weak=False)

    order = sig.receipt("D3", muted=False)

    with pytest.raises(WriteFailure):
        order.send()

    sig.disconnect(entry_b, sender="D3")

    with pytest.raises(ReceiptError):
        order.resume()


def test_newly_connected_receiver_cannot_take_over_pending_round() -> None:
    sig = Signal()
    use_ordered_set(sig)
    calls: list[str] = []
    state = {"attempts": 0}

    def entry_a(sender: t.Any, **kwargs: t.Any) -> str:
        calls.append("a")
        state["attempts"] += 1

        if state["attempts"] == 1:
            raise WriteFailure

        return "a-real"

    def late_entry(sender: t.Any, **kwargs: t.Any) -> str:
        calls.append("late")
        return "late"

    sig.connect(entry_a, weak=False)
    order = sig.receipt("O", muted=False)

    with pytest.raises(WriteFailure):
        order.send()

    sig.connect(late_entry, weak=False)

    # The late connection is excluded; the original pending receiver is retried.
    assert order.resume() == [(entry_a, "a-real")]
    assert calls == ["a", "a"]


def test_normal_send_is_not_a_resumable_order() -> None:
    sig = Signal()
    use_ordered_set(sig)
    calls: list[str] = []

    def good(sender: t.Any, **kwargs: t.Any) -> int:
        calls.append("good")
        return 1

    def bad(sender: t.Any, **kwargs: t.Any) -> t.Any:
        calls.append("bad")
        raise WriteFailure

    sig.connect(good, weak=False)
    sig.connect(bad, weak=False)

    # A normal send propagates the failure immediately, like it always did.
    with pytest.raises(WriteFailure):
        sig.send("x")

    # There is no retained partial round: a later ordinary send starts fresh and
    # calls the good receiver again rather than skipping it.
    with pytest.raises(WriteFailure):
        sig.send("x")

    assert calls == ["good", "bad", "good", "bad"]


async def test_async_resume_replays_only_failed_receiver() -> None:
    sig = Signal()
    use_ordered_set(sig)
    calls: list[str] = []

    async def entry_a(sender: t.Any, **kwargs: t.Any) -> int:
        calls.append("a")
        return 9

    state = {"attempts": 0}

    async def entry_b(sender: t.Any, **kwargs: t.Any) -> str:
        calls.append("b")
        state["attempts"] += 1

        if state["attempts"] == 1:
            raise WriteFailure

        return "b-real"

    sig.connect(entry_a, weak=False)
    sig.connect(entry_b, weak=False)

    order = sig.prepare("D3", muted=False)

    with pytest.raises(WriteFailure):
        await order.send_async()

    assert order.results == [(entry_a, 9)]

    resumed = await order.resume_async()
    assert resumed == [(entry_a, 9), (entry_b, "b-real")]
    assert calls == ["a", "b", "b"]


def test_cleanup_bookkeeping_prunes_connection_generations() -> None:
    sig = Signal()

    def receiver(sender: t.Any, **kwargs: t.Any) -> None:
        pass

    sig.connect(receiver, weak=False)
    sig.disconnect(receiver)
    assert sig._connection_generation

    sig._cleanup_bookkeeping()
    assert not sig._connection_generation


def test_receipt_does_not_inherit_another_signal_drill() -> None:
    drill_signal = Signal()
    order_signal = Signal()
    hits: list[t.Any] = []
    order_signal.connect(lambda sender, **kw: hits.append(sender), weak=False)

    with drill_signal.muted():
        order = order_signal.receipt("D2")
        assert order.mode == "live"
        assert order.send()

    assert hits == ["D2"]


def test_inherited_drill_context_without_claiming_ticket_writes_normally_after() -> (
    None
):
    sig = Signal()
    store: list[t.Any] = []
    sig.connect(lambda sender, **kw: store.append(sender), weak=False)

    async def subtask() -> None:
        # Only inherits the parent drill context; it claims no work order.
        await asyncio.sleep(0)
        assert sig.send("inside") == []

    async def main() -> None:
        with sig.muted():
            await asyncio.create_task(subtask())

        order = sig.receipt("D2")
        order.send()

    asyncio.run(main())
    assert store == ["D2"]
