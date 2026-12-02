"""
Tests for the bound-aware, acknowledgement-tracked merge.

The headline entry point :func:`run_four_step_batch` reproduces the duty-desk
scenario from the task statement in a single batch:

1. receive and acknowledge the provably-first item (C, key 4);
2. request the next item and observe the wait for route A even though B is
   already ready at the tied key 5 (A's signed lower bound is inclusive 5
   and A precedes B by registration order);
3. cancel that wait -- the started key computation of A is absorbed by the
   merge and is not restarted;
4. re-fetch, release A's key barrier and receive A with a stable sequence
   number; an unacknowledged re-fetch (and a cancelled probe) redelivers the
   same number; only acknowledgement advances to B.

The batch also reports the actual source/key completion counts, proving
A's original tag read and key computation each happen exactly once.

The module is both a pytest module (``pytest unittests/test_merge_reliable.py``)
and a standalone entry (``.venv/bin/python unittests/test_merge_reliable.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Optional

import pytest

import asyncstdlib as a
from asyncstdlib.heapq import MergeRoute, ReliableMerge


# ---------------------------------------------------------------------------
# Local doubles: barrier-controlled sources and key stand-ins
# ---------------------------------------------------------------------------


class Gate:
    """A barrier that a double waits on; ``started`` signals entry."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.entered = 0

    async def wait(self) -> None:
        self.entered += 1
        self.started.set()
        await self.release.wait()


class Tag:
    """A 货签 (goods tag) carrying its source name and sort key."""

    __slots__ = ("source", "key", "name")

    def __init__(self, source: str, key: Any, name: Optional[str] = None) -> None:
        self.source = source
        self.key = key
        self.name = name if name is not None else f"{source}-{key}"

    def __repr__(self) -> str:
        return f"Tag({self.name!r}, key={self.key!r})"


class TrackedSource:
    """Single-pass async source counting reads and closes, with barriers."""

    def __init__(
        self,
        name: str,
        tags: list[Tag],
        read_gate: Optional[Gate] = None,
        close_gate: Optional[Gate] = None,
    ) -> None:
        self.name = name
        self._tags = list(tags)
        self.read_gate = read_gate
        self.close_gate = close_gate
        self.anext_calls = 0
        self.item_completions = 0
        self.close_calls = 0

    def __aiter__(self) -> "TrackedSource":
        return self

    async def __anext__(self) -> Tag:
        self.anext_calls += 1
        if self.read_gate is not None:
            await self.read_gate.wait()
        if not self._tags:
            raise StopAsyncIteration
        tag = self._tags.pop(0)
        self.item_completions += 1
        return tag

    async def aclose(self) -> None:
        self.close_calls += 1
        if self.close_gate is not None:
            await self.close_gate.wait()


class KeyDouble:
    """Key substitute counting invocations and completions, optionally gated."""

    def __init__(self, name: str, gate: Optional[Gate] = None) -> None:
        self.name = name
        self.gate = gate
        self.calls = 0
        self.completions = 0
        self.items: list[Tag] = []

    async def __call__(self, tag: Tag) -> Any:
        self.calls += 1
        self.items.append(tag)
        if self.gate is not None:
            await self.gate.wait()
        self.completions += 1
        return tag.key


async def wait_until(predicate: Any, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition was not reached before timeout")
        await asyncio.sleep(0.005)


async def drain(merge: ReliableMerge[Tag]) -> list[Any]:
    """Receive and acknowledge every ticket until normal exhaustion."""
    tickets: list[Any] = []
    while True:
        try:
            ticket = await merge.get()
        except StopAsyncIteration:
            return tickets
        tickets.append(ticket)
        await merge.ack(ticket)


async def _async_values(values: list[Any]) -> Any:
    for value in values:
        yield value


class Scenario:
    """Wires the A/B/C doubles into a merge for one direction/order."""

    def __init__(self, reverse: bool, order: tuple[str, ...]) -> None:
        self.reverse = reverse
        self.order = order
        leader_key = 6 if reverse else 4
        tie_key = 5

        self.a_tag = Tag("A", tie_key)
        self.b_tag = Tag("B", tie_key)
        self.c_tag = Tag("C", leader_key)

        self.a_gate = Gate()
        self.a_key = KeyDouble("A-key", self.a_gate)
        self.b_key = KeyDouble("B-key")
        self.c_key = KeyDouble("C-key")

        self.a_source = TrackedSource("A", [self.a_tag])
        self.b_source = TrackedSource("B", [self.b_tag])
        self.c_source = TrackedSource("C", [self.c_tag])

        self.routes_by_name: dict[str, MergeRoute[Tag]] = {
            "A": MergeRoute(self.a_source, key=self.a_key, bound=5, name="A"),
            "B": MergeRoute(self.b_source, key=self.b_key, name="B"),
            "C": MergeRoute(self.c_source, key=self.c_key, name="C"),
        }
        self.merge = ReliableMerge(
            *(self.routes_by_name[name] for name in order),
            reverse=reverse,
        )

    def state(self, name: str) -> str:
        return self.routes_by_name[name].state

    def worker_done(self, name: str) -> bool:
        worker = self.routes_by_name[name].worker
        return worker is not None and worker.done()


# ---------------------------------------------------------------------------
# The requested four-step entry: receive / cancel / re-fetch + count audit
# ---------------------------------------------------------------------------


async def run_four_step_batch(reverse: bool = False) -> dict[str, int]:
    """Run the canonical A/B/C batch and return the completion counters."""
    scenario = Scenario(reverse=reverse, order=("A", "B", "C"))
    merge = scenario.merge

    await merge.start()
    # A has fetched its tag and its key computation is parked at the gate;
    # B already holds key 5 and C holds key 4.
    await wait_until(lambda: scenario.a_key.calls == 1 and scenario.a_gate.started.is_set())
    await wait_until(
        lambda: scenario.state("B") == "ready" and scenario.state("C") == "ready"
    )
    assert scenario.state("A") == "keying"

    # Step 1: C (key 4 ascending / key 6 descending) is provably global
    # next: its key beats both the exact B key and A's signed bound.
    ticket_c = await merge.get()
    assert ticket_c.seq == 1
    assert ticket_c.source == 2
    assert ticket_c.item is scenario.c_tag
    assert ticket_c.key == (6 if reverse else 4)
    await merge.ack(ticket_c)
    await wait_until(lambda: scenario.state("C") == "exhausted")

    # Step 2: the next fetch must wait for A even though B is ready at 5,
    # because A's inclusive bound 5 leaves a tie at key 5 where A (source 0)
    # precedes B (source 1).
    waiter = asyncio.create_task(merge.get())
    await asyncio.sleep(0.05)
    assert not waiter.done()
    assert merge._select() is None  # the proof cannot clear the A/B tie

    # Step 3: cancel the wait. The A key action stays alive in the merge.
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter
    assert scenario.a_key.calls == 1
    assert not scenario.a_gate.release.is_set()
    assert not scenario.worker_done("A")

    # Step 4: re-fetch, then release A's key barrier -> A's real key is 5.
    refetch = asyncio.create_task(merge.get())
    await asyncio.sleep(0.02)
    assert not refetch.done()
    scenario.a_gate.release.set()
    ticket_a = await asyncio.wait_for(refetch, timeout=2.0)
    assert ticket_a.seq == 2
    assert ticket_a.source == 0
    assert ticket_a.item is scenario.a_tag
    assert ticket_a.key == 5

    # Unacknowledged redelivery: a plain re-get returns the same ticket...
    redelivered = await merge.get()
    assert redelivered is ticket_a
    assert redelivered.seq == ticket_a.seq == 2
    # ...and a cancelled probe fetch followed by another re-get keeps the
    # same stable number and the same original tag.
    probe = asyncio.create_task(merge.get())
    probe.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await probe
    again = await merge.get()
    assert again.seq == 2
    assert again.item is scenario.a_tag

    counts: dict[str, int] = {
        "A_anext_calls": scenario.a_source.anext_calls,
        "A_tag_completions": scenario.a_source.item_completions,
        "A_key_calls": scenario.a_key.calls,
        "A_key_completions": scenario.a_key.completions,
        "B_tag_completions": scenario.b_source.item_completions,
        "B_key_calls": scenario.b_key.calls,
        "C_tag_completions": scenario.c_source.item_completions,
        "C_key_calls": scenario.c_key.calls,
    }
    # The core audit: A's original tag and key were each done exactly once.
    assert counts["A_tag_completions"] == 1
    assert counts["A_key_calls"] == 1
    assert counts["A_key_completions"] == 1
    assert counts["B_key_calls"] == 1
    assert counts["C_key_calls"] == 1

    # Confirming A retires seq 2; only then does B (tied key 5, later
    # registration) become the next delivery with seq 3.
    await merge.ack(ticket_a)
    ticket_b = await asyncio.wait_for(merge.get(), timeout=2.0)
    assert ticket_b.seq == 3
    assert ticket_b.source == 1
    assert ticket_b.item is scenario.b_tag
    assert ticket_b.key == 5
    await merge.ack(ticket_b)
    await wait_until(lambda: scenario.state("B") == "exhausted")

    try:
        await merge.get()
    except StopAsyncIteration:
        pass
    else:  # pragma: no cover - guarded by the assertion above
        raise AssertionError("merge should be exhausted after A, B and C")

    await merge.aclose()
    counts["A_close_calls"] = scenario.a_source.close_calls
    counts["B_close_calls"] = scenario.b_source.close_calls
    counts["C_close_calls"] = scenario.c_source.close_calls
    assert counts["A_close_calls"] == 1
    assert counts["B_close_calls"] == 1
    assert counts["C_close_calls"] == 1
    return counts


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True], ids=["ascending", "descending"])
async def test_four_step_batch_receive_cancel_refetch_counts(reverse: bool) -> None:
    """The requested entry: four-step batch with actual completion counts."""
    counts = await run_four_step_batch(reverse=reverse)
    assert counts["A_tag_completions"] == 1
    assert counts["A_key_completions"] == 1


def test_four_step_entry_runs_under_plain_asyncio() -> None:
    """Run the same batch as a standalone asyncio entry without pytest-asyncio."""
    counts = asyncio.run(run_four_step_batch(reverse=False))
    assert counts["A_tag_completions"] == 1
    assert counts["A_key_calls"] == 1
    assert counts["A_key_completions"] == 1


def main() -> int:
    """Standalone entry point: ``python unittests/test_merge_reliable.py``."""
    counts = asyncio.run(run_four_step_batch(reverse=False))
    print("four-step merge batch passed; source/key completion counts:")
    for name, value in counts.items():
        print(f"  {name}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ---------------------------------------------------------------------------
# Rule variants: swapped registration order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_swapped_registration_order_changes_tie_rule() -> None:
    # Register the ready tie route B first (index 0) and the gated bound
    # route A second (index 1); C (key 4) stays the provable leader.
    scenario = Scenario(reverse=False, order=("B", "A", "C"))
    merge = scenario.merge

    await merge.start()
    await wait_until(lambda: scenario.a_key.calls == 1 and scenario.a_gate.started.is_set())
    await wait_until(
        lambda: scenario.state("B") == "ready" and scenario.state("C") == "ready"
    )

    ticket_c = await merge.get()
    assert (ticket_c.seq, ticket_c.source, ticket_c.key) == (1, 2, 4)
    await merge.ack(ticket_c)
    await wait_until(lambda: scenario.state("C") == "exhausted")

    # B at (key 5, index 0) is now provable against A's inclusive bound 5
    # at index 1: the earlier registration wins the tie, so B is delivered
    # immediately while A's key is still paused.
    ticket_b = await merge.get()
    assert ticket_b.seq == 2
    assert ticket_b.source == 0
    assert ticket_b.item is scenario.b_tag
    assert scenario.a_key.calls == 1
    assert not scenario.a_gate.release.is_set()
    await merge.ack(ticket_b)
    await wait_until(lambda: scenario.state("B") == "exhausted")

    waiter = asyncio.create_task(merge.get())
    await asyncio.sleep(0.05)
    assert not waiter.done()
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter

    refetch = asyncio.create_task(merge.get())
    await asyncio.sleep(0.02)
    assert not refetch.done()
    scenario.a_gate.release.set()
    ticket_a = await asyncio.wait_for(refetch, timeout=2.0)
    assert ticket_a.seq == 3
    assert ticket_a.source == 1
    assert ticket_a.item is scenario.a_tag
    assert (await merge.get()).seq == 3
    await merge.ack(ticket_a)
    await wait_until(lambda: scenario.state("A") == "exhausted")

    with pytest.raises(StopAsyncIteration):
        await merge.get()
    await merge.aclose()

    assert scenario.a_source.item_completions == 1
    assert scenario.a_key.calls == 1
    assert scenario.a_key.completions == 1
    assert scenario.a_source.close_calls == 1


# ---------------------------------------------------------------------------
# Close semantics and normal end with started actions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_waits_for_first_route_first_key_action() -> None:
    """Pause the first key of the first route; close settles the action first."""
    a_gate = Gate()
    a_key = KeyDouble("A-key", a_gate)
    a_source = TrackedSource("A", [Tag("A", 5)])
    b_source = TrackedSource("B", [Tag("B", 1)])
    merge = ReliableMerge(
        MergeRoute(a_source, key=a_key, bound=5, name="A"),
        MergeRoute(b_source, key=lambda tag: tag.key, name="B"),
    )

    await merge.start()
    await wait_until(lambda: a_key.calls == 1 and a_gate.started.is_set())
    await wait_until(lambda: merge.routes[1].state == "ready")

    close_task = asyncio.create_task(merge.aclose())
    await asyncio.sleep(0.05)
    # Close must not report completion while the started key action is stuck.
    assert not close_task.done()
    assert a_source.close_calls == 0

    a_gate.release.set()
    await asyncio.wait_for(close_task, timeout=2.0)

    # The started key computation settled exactly once, then owned inputs
    # were closed exactly once.
    assert a_key.completions == 1
    assert a_source.item_completions == 1
    assert a_source.close_calls == 1
    assert b_source.close_calls == 1
    assert merge.routes[0].worker is not None and merge.routes[0].worker.done()

    # Close is idempotent.
    await merge.aclose()
    assert a_source.close_calls == 1
    assert b_source.close_calls == 1


@pytest.mark.asyncio
async def test_close_waits_for_started_read_action() -> None:
    """A stalled underlying read is also settled before close completes."""
    read_gate = Gate()
    source = TrackedSource("R", [Tag("R", 7)], read_gate=read_gate)
    merge = ReliableMerge(MergeRoute(source, key=lambda tag: tag.key))

    await merge.start()
    await wait_until(lambda: read_gate.entered == 1 and read_gate.started.is_set())

    close_task = asyncio.create_task(merge.aclose())
    await asyncio.sleep(0.05)
    assert not close_task.done()
    assert source.close_calls == 0

    read_gate.release.set()
    await asyncio.wait_for(close_task, timeout=2.0)
    assert source.item_completions == 1
    assert source.close_calls == 1


@pytest.mark.asyncio
async def test_close_does_not_close_borrowed_input() -> None:
    owned = TrackedSource("owned", [Tag("O", 1), Tag("O", 3)])
    borrowed = TrackedSource("borrowed", [Tag("P", 2)])
    merge = ReliableMerge(
        MergeRoute(owned, key=lambda tag: tag.key, name="O"),
        MergeRoute(borrowed, key=lambda tag: tag.key, owned=False, name="P"),
    )

    tickets = await drain(merge)
    order = [(ticket.seq, ticket.item.source, ticket.key) for ticket in tickets]
    assert order == [(1, "O", 1), (2, "P", 2), (3, "O", 3)]

    await merge.aclose()
    assert owned.close_calls == 1
    assert borrowed.close_calls == 0

    # The borrowed iterator remains the caller's responsibility and is still
    # closable by its owner after the merger closed.
    await borrowed.aclose()
    assert borrowed.close_calls == 1


@pytest.mark.asyncio
async def test_single_route_normal_end_counts_started_actions() -> None:
    source = TrackedSource("S", [Tag("S", 1), Tag("S", 2), Tag("S", 3)])
    key = KeyDouble("S-key")
    merge = ReliableMerge(MergeRoute(source, key=key))

    seen: list[tuple[int, Any]] = []
    for expected_seq, expected_key in enumerate((1, 2, 3), start=1):
        ticket = await merge.get()
        assert ticket.seq == expected_seq
        assert ticket.key == expected_key
        seen.append((ticket.seq, ticket.item.name))
        await merge.ack(ticket)

    with pytest.raises(StopAsyncIteration):
        await merge.get()

    assert seen == [(1, "S-1"), (2, "S-2"), (3, "S-3")]
    assert source.item_completions == 3
    assert source.anext_calls == 4  # three tags plus the terminal StopAsyncIteration
    assert key.calls == 3
    assert key.completions == 3
    route = merge.routes[0]
    assert route.item_count == 3
    assert route.key_calls == 3

    await merge.aclose()
    assert source.close_calls == 1


@pytest.mark.asyncio
async def test_only_one_route_remains_streams_without_proof_wait() -> None:
    """After a route exhausts, the sole remaining route is streamed directly."""
    source_a = TrackedSource("A", [Tag("A", 1), Tag("A", 4)])
    source_b = TrackedSource("B", [Tag("B", 2)])
    merge = ReliableMerge(
        MergeRoute(source_a, key=lambda tag: tag.key),
        MergeRoute(source_b, key=lambda tag: tag.key),
    )

    tickets = await drain(merge)
    order = [(ticket.seq, ticket.source, ticket.key) for ticket in tickets]
    assert order == [(1, 0, 1), (2, 1, 2), (3, 0, 4)]

    await merge.aclose()
    assert source_b.item_completions == 1
    assert source_a.item_completions == 2
    assert source_a.close_calls == 1
    assert source_b.close_calls == 1


# ---------------------------------------------------------------------------
# Cancellation absorption and API compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_wait_keeps_started_read_as_next_item() -> None:
    read_gate = Gate()
    r_tag = Tag("R", 7)
    source = TrackedSource("R", [r_tag], read_gate=read_gate)
    merge = ReliableMerge(MergeRoute(source, key=lambda tag: tag.key))

    await merge.start()
    await wait_until(lambda: read_gate.started.is_set())

    waiting = asyncio.create_task(merge.get())
    await asyncio.sleep(0.05)
    assert not waiting.done()
    waiting.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiting

    # The cancelled fetch must not have cancelled/restarted the read.
    assert source.anext_calls == 1
    assert source.item_completions == 0
    assert not merge.routes[0].worker.done()

    read_gate.release.set()
    ticket = await asyncio.wait_for(merge.get(), timeout=2.0)
    assert ticket.seq == 1
    assert ticket.item is r_tag
    assert ticket.key == 7
    assert source.item_completions == 1
    assert source.anext_calls == 1

    await merge.ack(ticket)
    with pytest.raises(StopAsyncIteration):
        await merge.get()
    await merge.aclose()


@pytest.mark.asyncio
async def test_reliable_merge_accepts_raw_iterables_and_merge_key() -> None:
    merge = ReliableMerge(
        _async_values([1, 3]),
        _async_values([2, 4]),
        key=lambda value: value,
    )
    received: list[tuple[int, int]] = []
    for _ in range(4):
        ticket = await merge.get()
        received.append((ticket.seq, ticket.item))
        await merge.ack(ticket)
    assert received == [(1, 1), (2, 2), (3, 3), (4, 4)]
    with pytest.raises(StopAsyncIteration):
        await merge.get()
    await merge.aclose()


@pytest.mark.asyncio
async def test_ack_rejects_unknown_and_duplicate_sequences() -> None:
    source = TrackedSource("S", [Tag("S", 1)])
    merge = ReliableMerge(MergeRoute(source, key=lambda tag: tag.key))
    ticket = await merge.get()
    with pytest.raises(ValueError):
        await merge.ack(ticket.seq + 1)
    await merge.ack(ticket)
    with pytest.raises(RuntimeError):
        await merge.ack(ticket.seq)
    with pytest.raises(StopAsyncIteration):
        await merge.get()
    await merge.aclose()


@pytest.mark.asyncio
async def test_lower_upper_bound_kwargs_and_confirm_alias() -> None:
    low_source = TrackedSource("L", [Tag("L", 5)])
    high_source = TrackedSource("H", [Tag("H", 6)])
    ascending = ReliableMerge(
        MergeRoute(low_source, key=lambda tag: tag.key, lower_bound=5),
        MergeRoute(high_source, key=lambda tag: tag.key),
    )
    first = await ascending.get()
    assert first.seq == 1 and first.key == 5
    await ascending.confirm(first)
    second = await ascending.get()
    assert second.seq == 2 and second.key == 6
    await ascending.acknowledge(second.seq)
    await ascending.aclose()
    assert low_source.close_calls == 1 and high_source.close_calls == 1

    top_source = TrackedSource("T", [Tag("T", 6)])
    bottom_source = TrackedSource("B", [Tag("B", 4)])
    descending = ReliableMerge(
        MergeRoute(top_source, key=lambda tag: tag.key, upper_bound=6),
        MergeRoute(bottom_source, key=lambda tag: tag.key),
        reverse=True,
    )
    top = await descending.get()
    assert top.key == 6
    await descending.confirm(top)
    bottom = await descending.get()
    assert bottom.key == 4
    await descending.ack(bottom)
    await descending.close()
    assert top_source.close_calls == 1 and bottom_source.close_calls == 1

    with pytest.raises(ValueError):
        MergeRoute(TrackedSource("X", []), bound=1, lower_bound=2)


@pytest.mark.asyncio
async def test_get_after_close_is_rejected() -> None:
    source = TrackedSource("S", [Tag("S", 1)])
    merge = ReliableMerge(MergeRoute(source, key=lambda tag: tag.key))
    await merge.aclose()
    with pytest.raises(RuntimeError):
        await merge.get()
    assert source.close_calls == 1
    await merge.aclose()
    assert source.close_calls == 1


@pytest.mark.asyncio
async def test_plain_unbounded_merge_remains_available() -> None:
    ascending = [item async for item in a.merge(_async_values([1, 4]), _async_values([2, 3]))]
    assert ascending == [1, 2, 3, 4]

    descending = [
        item
        async for item in a.merge(
            _async_values([4, 1]), _async_values([3, 2]), reverse=True
        )
    ]
    assert descending == [4, 3, 2, 1]

    with_key = [
        item
        async for item in a.merge(
            _async_values([("a", 1), ("b", 4)]),
            _async_values([("c", 2), ("d", 3)]),
            key=lambda pair: pair[1],
        )
    ]
    assert [pair[1] for pair in with_key] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_public_aliases_point_to_same_implementation() -> None:
    assert a.ReliableMerge is ReliableMerge
    assert a.BoundedMerge is ReliableMerge
    assert a.TrackedMerge is ReliableMerge
    assert a.AckMerge is ReliableMerge
    assert a.bounded_merge is ReliableMerge
    assert a.reliable_merge is ReliableMerge
    assert ReliableMerge is a.ReliableMerge
    assert hasattr(ReliableMerge, "receive")
    assert hasattr(ReliableMerge, "fetch")
    assert hasattr(ReliableMerge, "next")
    assert hasattr(ReliableMerge, "close")
    assert hasattr(MergeRoute, "__init__")


@pytest.mark.asyncio
async def test_ticket_tuple_access_and_list_of_routes_constructor() -> None:
    tag = Tag("S", 1)
    source = TrackedSource("S", [tag])
    routes = [MergeRoute(source, key=lambda value: value.key)]
    merge = ReliableMerge(routes)  # single list of routes is unpacked
    ticket = await merge.next()
    assert ticket[0] == ticket.seq == 1
    assert ticket[1] is tag
    assert ticket[2] == ticket.source == 0
    assert ticket.id == ticket.number == ticket.seq
    seq, item = ticket
    assert seq == 1 and item is tag
    await merge.ack(ticket)
    await merge.aclose()
    assert source.close_calls == 1
