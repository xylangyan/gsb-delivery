from __future__ import annotations

import collections.abc as c
import gc
import typing as t
from collections import defaultdict

import pytest

import blinker


class OrderedSet(set[t.Any]):
    """A set that iterates in insertion order."""

    def __init__(self, items: c.Iterable[t.Any] = ()) -> None:
        super().__init__(items)
        self._order: list[t.Any] = list(items)

    def add(self, item: t.Any) -> None:
        if item not in self._order:
            self._order.append(item)

        super().add(item)

    def discard(self, item: t.Any) -> None:
        if item in self._order:
            self._order.remove(item)

        super().discard(item)

    def __iter__(self) -> c.Iterator[t.Any]:
        return iter(self._order)

    def __or__(self, other: c.Iterable[t.Any]) -> OrderedSet:
        result = OrderedSet(self._order)

        for item in other:
            result.add(item)

        return result


class Logger:
    def __init__(self, name: str, calls: list[str]) -> None:
        self.name = name
        self.calls = calls
        self.rounds: list[int] = []

    def __call__(self, sender: t.Any, round: blinker.Round = None, **kw: t.Any) -> str:
        self.calls.append(self.name)

        if round is not None:
            self.rounds.append(round.round)

        return self.name


def make_signal() -> blinker.Signal:
    sig = blinker.Signal()
    sig.set_class = OrderedSet
    sig._by_sender = defaultdict(OrderedSet)
    sig._by_receiver = defaultdict(OrderedSet)
    return sig


def test_receipted_send_matches_and_dedupes() -> None:
    sig = make_signal()
    calls: list[str] = []
    any_receiver = Logger("any", calls)
    sender_receiver = Logger("sender", calls)

    sig.connect(any_receiver, weak=False)
    sig.connect(sender_receiver, sender="cabinet", weak=False)

    receipt = sig.send_with_receipt("cabinet", token=1)

    assert calls == ["any", "sender"]
    assert receipt.sender == "cabinet"
    assert receipt.round == 1
    assert receipt.receivers == [any_receiver, sender_receiver]
    assert receipt.results == [
        (any_receiver, "any"),
        (sender_receiver, "sender"),
    ]
    assert receipt.failed == []


def test_receipted_send_disconnects_between_rounds() -> None:
    sig = make_signal()
    calls: list[str] = []
    rounds: list[blinker.Round] = []
    round_records: list[tuple[str, int]] = []

    b = Logger("B", calls)
    c = Logger("C", calls)

    sig.connect(b, sender="cabinet", weak=False)

    def second(sender: t.Any, round: blinker.Round) -> None:
        round_records.append(("C", round.round))

    def start_round_two(sender: t.Any, round: blinker.Round) -> None:
        calls.append("A")
        round_records.append(("A", round.round))

        if round.round != 1:
            return

        sig.disconnect(b, sender="cabinet")
        sig.connect(c, sender="cabinet", weak=False)
        sig.connect(second, sender="cabinet", weak=False)
        rounds.append(round.send(local=[start_round_two, second]))

    sig.connect(start_round_two, weak=False)
    first = sig.send_with_receipt("cabinet")

    # A opens round 2, which sees B replaced by C and the new receiver. The
    # fixed round-1 list still finishes with B, and it is a separate receipt.
    assert calls == ["A", "A", "B"]
    assert round_records == [("A", 1), ("A", 2), ("C", 2)]
    assert first.round == 1
    assert first.receivers == [start_round_two, b]
    assert rounds[0].round == 2
    assert rounds[0].receivers == [start_round_two, second]

    third = sig.send_with_receipt("cabinet")
    assert third.round == 3
    assert third.receivers == [start_round_two, c, second]


def test_round_two_opened_from_callback_sees_new_registration() -> None:
    sig = make_signal()
    calls: list[str] = []

    b = Logger("B", calls)
    c = Logger("C", calls)

    sig.connect(b, sender="cabinet", weak=False)

    nested: list[blinker.Round] = []

    def a_receiver(sender: t.Any, round: blinker.Round) -> None:
        calls.append("A")
        sig.disconnect(b, sender="cabinet")
        sig.connect(c, sender="cabinet", weak=False)

        if round.round == 1:
            nested.append(round.send())

    sig.connect(a_receiver, weak=False)

    outer = sig.send_with_receipt("cabinet")

    # Round 1 keeps B even though A disconnected it before round 2 opened.
    assert calls.count("A") == 2
    assert "B" in calls
    assert "C" in calls
    assert nested[0].round == 2
    assert nested[0].receivers == [a_receiver, c]
    assert outer.round == 1
    assert outer.receivers == [a_receiver, b]


def test_round_cancel_skips_later_receiver() -> None:
    sig = make_signal()
    calls: list[str] = []

    b = Logger("B", calls)
    c = Logger("C", calls)

    def cancelling(sender: t.Any, round: blinker.Round) -> None:
        calls.append("A")
        round.cancel(b)

    sig.connect(cancelling, weak=False)
    sig.connect(b, sender="cabinet", weak=False)
    sig.connect(c, sender="cabinet", weak=False)

    receipt = sig.send_with_receipt("cabinet")

    assert calls == ["A", "C"]
    assert receipt.receivers == [cancelling, c]


def test_round_cancel_skips_registered_receiver_behind_stand_in() -> None:
    sig = make_signal()
    calls: list[str] = []

    b = Logger("B", calls)
    c = Logger("C", calls)

    def cancelling(sender: t.Any, round: blinker.Round) -> None:
        calls.append("A")
        round.cancel(b)

    def local_cancelling(sender: t.Any, round: blinker.Round) -> None:
        cancelling(sender, round)

    def local_b(sender: t.Any, round: blinker.Round) -> None:
        calls.append("local B")

    sig.connect(cancelling, weak=False)
    sig.connect(b, sender="cabinet", weak=False)
    sig.connect(c, sender="cabinet", weak=False)

    receipt = sig.send_with_receipt(
        "cabinet", local={cancelling: local_cancelling, b: local_b, c: c}
    )

    assert calls == ["A", "C"]
    assert receipt.receivers == [local_cancelling, c]


def test_weak_receiver_with_no_refs_is_skipped() -> None:
    sig = make_signal()
    calls: list[str] = []

    class Receiver:
        def __call__(self, sender: t.Any, round: blinker.Round) -> None:
            calls.append("weak")

    weak_receiver = Receiver()
    sig.connect(weak_receiver)

    del weak_receiver
    gc.collect()

    receipt = sig.send_with_receipt("cabinet")

    assert calls == []
    assert receipt.receivers == []


def test_error_mid_round_records_only_completed_calls() -> None:
    sig = make_signal()
    calls: list[str] = []

    a = Logger("A", calls)

    def failing(sender: t.Any, round: blinker.Round) -> None:
        calls.append("B")
        raise ValueError("boom")

    c = Logger("C", calls)

    sig.connect(a, weak=False)
    sig.connect(failing, sender="cabinet", weak=False)
    sig.connect(c, sender="cabinet", weak=False)

    with pytest.raises(ValueError) as caught:
        sig.send_with_receipt("cabinet")

    assert calls == ["A", "B"]
    assert caught.value.round.round == 1
    assert caught.value.receipt.receivers == [a]
    assert caught.value.receipt.failed == [(failing, caught.value)]

    # A fresh call opens a normal new round.
    sig.disconnect(failing, sender="cabinet")
    second = sig.send_with_receipt("cabinet")

    assert second.round == 2
    assert second.receivers == [a, c]


def test_error_does_not_mark_failed_receiver_as_completed() -> None:
    sig = make_signal()

    def failing(sender: t.Any, round: blinker.Round) -> None:
        raise RuntimeError("nope")

    sig.connect(failing, weak=False)

    with pytest.raises(RuntimeError) as caught:
        sig.send_with_receipt("cabinet")

    receipt = caught.value.receipt
    assert receipt.receivers == []
    assert receipt.results == []
    assert receipt.failed == [(failing, caught.value)]


def test_local_receiver_mapping_avoids_real_receiver() -> None:
    sig = make_signal()
    real_calls: list[str] = []
    local_calls: list[str] = []

    real = Logger("real", real_calls)
    sig.connect(real, weak=False)

    def local(sender: t.Any, round: blinker.Round, **kw: t.Any) -> str:
        local_calls.append("local")
        return "local"

    receipt = sig.send_with_receipt("cabinet", local={real: local})

    assert real_calls == []
    assert local_calls == ["local"]
    assert receipt.receivers == [local]
    assert list(real_calls) == []


def test_local_receiver_iterable_replaces_all() -> None:
    sig = make_signal()
    real_calls: list[str] = []

    sig.connect(Logger("one", real_calls), weak=False)
    sig.connect(Logger("two", "cabinet"), sender="cabinet", weak=False)

    def local(sender: t.Any, round: blinker.Round) -> str:
        return "local"

    receipt = sig.send_with_receipt("cabinet", local=[local])

    assert real_calls == []
    assert receipt.receivers == [local]


def test_ordinary_send_unchanged() -> None:
    sig = make_signal()
    calls: list[t.Any] = []

    def receiver(sender: t.Any, **kw: t.Any) -> None:
        calls.append(sender)

    sig.connect(receiver, weak=False)
    sig.send("cabinet", extra=True)

    assert calls == ["cabinet"]


def test_normal_receivers_still_work_with_receipted_send() -> None:
    sig = make_signal()
    calls: list[t.Any] = []

    def receiver(sender: t.Any) -> None:
        calls.append(sender)

    sig.connect(receiver, weak=False)

    receipt = sig.send_with_receipt("cabinet")

    assert calls == ["cabinet"]
    assert receipt.receivers == [receiver]


def test_rounds_are_numbered_per_sender() -> None:
    sig = make_signal()

    first = sig.send_with_receipt("one")
    second = sig.send_with_receipt("two")
    third = sig.send_with_receipt("one")

    assert first.round == 1
    assert second.round == 1
    assert third.round == 2


def test_open_round_fixes_receiver_list_before_send() -> None:
    sig = make_signal()
    calls: list[str] = []

    a = Logger("A", calls)
    sig.connect(a, weak=False)

    opened = sig.open_round("cabinet")
    b = Logger("B", calls)
    sig.connect(b, sender="cabinet", weak=False)

    sent = opened.send()

    assert sent is opened
    assert sent.round == 1
    assert sent.receivers == [a]
    assert calls == ["A"]


def test_round_send_local_override_rebuilds_stand_ins() -> None:
    sig = make_signal()
    real_calls: list[str] = []
    local_calls: list[str] = []

    real = Logger("real", real_calls)
    sig.connect(real, weak=False)

    def local(sender: t.Any, round: blinker.Round) -> None:
        local_calls.append("local")

    opened = sig.open_round("cabinet")
    sent = opened.send(local=[local])

    assert real_calls == []
    assert local_calls == ["local"]
    assert sent.receivers == [local]


def test_connect_and_disconnect_still_work() -> None:
    sig = make_signal()
    calls: list[str] = []

    a = Logger("A", calls)
    sig.connect(a, weak=False)
    sig.send("cabinet")
    assert calls == ["A"]

    sig.disconnect(a)
    sig.send("cabinet")
    assert calls == ["A"]
