"""
    pint.testsuite.test_context_tasks
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Tests for task-local behaviour of active contexts: two asyncio tasks
    (or threads) may hold different contexts on the same registry at the
    same time and interleave freely, while single-task code keeps the
    historical behaviour.

    :copyright: 2022 by Pint Authors, see AUTHORS for more details.
    :license: BSD, see LICENSE for more details.
"""

from __future__ import annotations

import asyncio

import pytest

from pint import Context, DimensionalityError, UnitRegistry
from pint.util import UnitsContainer

COUNT = UnitsContainer({"[count]": 1})
LENGTH = UnitsContainer({"[length]": 1})


def build_registry() -> UnitRegistry:
    ureg = UnitRegistry(None)
    ureg.define("tick = [count]")
    ureg.define("mm = [length]")
    # pulse is a derived unit of tick; calibration contexts redefine it.
    ureg.define("pulse = 1 tick")
    return ureg


def make_calibration(name: str, pulse_ticks: float, tick_mm: float) -> Context:
    """A calibration sheet: redefines pulse against tick (same dimensionality)
    and relates tick to mm (across dimensionalities).
    """
    ctx = Context(name)
    ctx.redefine(f"pulse = {pulse_ticks} tick")
    ctx.add_transformation(
        COUNT, LENGTH, lambda ureg, x: x * tick_mm * ureg.mm / ureg.tick
    )
    return ctx


def test_interleaved_tasks_keep_their_own_context():
    """Two coroutines on one registry interleave while each holds its own
    context; conversions always use the context of the running task.
    """
    ureg = build_registry()
    ureg.add_context(make_calibration("calA", 4, 2))
    ureg.add_context(make_calibration("calB", 6, 3))

    results = {}

    async def batch(name, ctx_name, entered, resume):
        with ureg.context(ctx_name):
            reading = ureg.Quantity(2, "pulse")  # registered once, reused
            results[name, "tick1"] = reading.m_as("tick")
            entered.set()
            await resume.wait()  # yield while holding the context
            results[name, "mm"] = reading.m_as("mm")
            results[name, "tick2"] = reading.m_as("tick")

    async def main():
        a_entered, a_resume, b_entered, b_resume = (
            asyncio.Event() for _ in range(4)
        )
        task_a = asyncio.create_task(batch("A", "calA", a_entered, a_resume))
        await a_entered.wait()  # A enabled its context and is now waiting
        task_b = asyncio.create_task(batch("B", "calB", b_entered, b_resume))
        await b_entered.wait()  # B enabled its own context and read once
        b_resume.set()
        await task_b
        a_resume.set()  # only now A resumes
        await task_a

    asyncio.run(main())

    # same-dimensionality conversion through the redefined unit
    assert results["A", "tick1"] == 8
    assert results["A", "tick2"] == 8
    assert results["B", "tick1"] == 12
    # cross-dimensionality conversion through the context transformation
    assert results["A", "mm"] == 16
    assert results["B", "mm"] == 36

    # quantities produced inside the tasks keep working with the registry
    total = ureg.Quantity(results["A", "mm"], "mm") + ureg.Quantity(
        results["B", "mm"], "mm"
    )
    assert total.m_as("mm") == 52

    # after leaving the contexts, the base definition applies again
    assert not ureg._active_ctx
    assert ureg.Quantity(2, "pulse").m_as("tick") == 2
    with pytest.raises(DimensionalityError):
        ureg.Quantity(2, "pulse").to("mm")


def test_cancelled_nested_correction_does_not_leak():
    """A task enters a temporary correction layer and cancels it midway;
    its own outer context still applies afterwards and no other caller
    ever sees the correction.
    """
    ureg = build_registry()
    ureg.add_context(make_calibration("calA", 4, 2))
    ureg.add_context(make_calibration("calB", 6, 3))
    correction = Context("correction")
    correction.redefine("pulse = 100 tick")
    ureg.add_context(correction)

    results = {}

    async def batch_b(b_in_fix, b_leave_fix, done):
        with ureg.context("calB"):
            results["B_before"] = ureg.Quantity(2, "pulse").m_as("tick")
            try:
                with ureg.context("correction"):
                    results["B_fix"] = ureg.Quantity(2, "pulse").m_as("tick")
                    b_in_fix.set()
                    await b_leave_fix.wait()
                    raise RuntimeError("correction cancelled")
            except RuntimeError:
                pass
            results["B_after"] = ureg.Quantity(2, "pulse").m_as("tick")
        done.set()

    async def batch_a(a_go, a_done):
        with ureg.context("calA"):
            await a_go.wait()
            results["A"] = ureg.Quantity(2, "pulse").m_as("tick")
            a_done.set()

    async def main():
        b_in_fix, b_leave_fix, a_go, a_done, b_done = (
            asyncio.Event() for _ in range(5)
        )
        task_b = asyncio.create_task(batch_b(b_in_fix, b_leave_fix, b_done))
        await b_in_fix.wait()  # B is inside the temporary correction
        task_a = asyncio.create_task(batch_a(a_go, a_done))
        a_go.set()
        await a_done.wait()  # A reads while B's correction is active
        b_leave_fix.set()
        await asyncio.gather(task_b, task_a)

    asyncio.run(main())

    assert results["B_before"] == 12
    assert results["B_fix"] == 200
    # after the cancelled correction, B continues with its previous values
    assert results["B_after"] == 12
    # A never observed B's correction
    assert results["A"] == 8
    # neither does any other caller
    assert not ureg._active_ctx
    assert ureg.Quantity(2, "pulse").m_as("tick") == 2


def test_reregistered_context_uses_latest_definition():
    """Re-registering a same-named context with modified definitions is
    honoured both on a cold registry and when the cache is already warm.
    """
    # cold: the modified sheet is the only one ever registered
    cold = build_registry()
    cold.add_context(make_calibration("cal", 8, 5))
    with cold.context("cal"):
        assert cold.Quantity(2, "pulse").m_as("tick") == 16
        assert cold.Quantity(2, "pulse").m_as("mm") == 80

    # warm: an older sheet was used before being replaced
    warm = build_registry()
    warm.add_context(make_calibration("cal", 4, 2))
    with warm.context("cal"):
        assert warm.Quantity(2, "pulse").m_as("tick") == 8
        assert warm.Quantity(2, "pulse").m_as("mm") == 16
    warm.remove_context("cal")
    warm.add_context(make_calibration("cal", 8, 5))
    with warm.context("cal"):
        assert warm.Quantity(2, "pulse").m_as("tick") == 16
        assert warm.Quantity(2, "pulse").m_as("mm") == 80
    assert warm.Quantity(2, "pulse").m_as("tick") == 2

    # a context object modified in place must not hit a stale cache either
    ctx = make_calibration("cal2", 4, 2)
    warm.add_context(ctx)
    with warm.context("cal2"):
        assert warm.Quantity(2, "pulse").m_as("tick") == 8
    ctx.redefinitions.clear()
    ctx.redefine("pulse = 10 tick")
    with warm.context("cal2"):
        assert warm.Quantity(2, "pulse").m_as("tick") == 20


def test_nested_context_inherits_defaults_within_each_task():
    """A nested context inherits the arguments it does not override from
    the enclosing context of the current task only.
    """
    ureg = build_registry()
    ureg.define("second = [time]")
    cal = Context("cal", defaults={"k": 2})
    cal.redefine("pulse = 4 tick")
    cal.add_transformation(
        COUNT, LENGTH, lambda ureg, x, k: x * k * ureg.mm / ureg.tick
    )
    ureg.add_context(cal)
    extra = Context("extra")  # no defaults of its own
    extra.add_transformation(
        UnitsContainer({"[time]": 1}),
        LENGTH,
        lambda ureg, x, k: x * k * ureg.mm / ureg.second,
    )
    ureg.add_context(extra)

    results = {}

    async def worker(name, k, entered, resume):
        with ureg.context("cal", k=k):
            with ureg.context("extra"):
                # extra does not define k; it is inherited from cal
                results[name, 1] = ureg.Quantity(2, "second").m_as("mm")
                results[name, "pulse"] = ureg.Quantity(2, "pulse").m_as("mm")
                entered.set()
                await resume.wait()
                results[name, 2] = ureg.Quantity(2, "second").m_as("mm")

    async def main():
        a_entered, a_resume, b_entered, b_resume = (
            asyncio.Event() for _ in range(4)
        )
        task_a = asyncio.create_task(worker("A", 3, a_entered, a_resume))
        task_b = asyncio.create_task(worker("B", 5, b_entered, b_resume))
        await a_entered.wait()
        await b_entered.wait()
        a_resume.set()
        b_resume.set()
        await asyncio.gather(task_a, task_b)

    asyncio.run(main())

    assert results["A", 1] == 6  # 2 s * k=3
    assert results["A", "pulse"] == 24  # 2 pulse * 4 tick/pulse * k=3
    assert results["B", 1] == 10
    assert results["B", "pulse"] == 40
    assert results["A", 2] == 6
    assert results["B", 2] == 10


def test_single_task_nesting_unchanged():
    """Plain single-task usage and imperative enable/disable keep their
    historical behaviour.
    """
    ureg = build_registry()
    ureg.add_context(make_calibration("calA", 4, 2))
    ureg.add_context(make_calibration("calB", 6, 3))

    ureg.enable_contexts("calA")
    assert ureg.Quantity(2, "pulse").m_as("tick") == 8
    ureg.enable_contexts("calB")
    assert ureg.Quantity(2, "pulse").m_as("tick") == 12
    ureg.disable_contexts(1)
    assert ureg.Quantity(2, "pulse").m_as("tick") == 8
    ureg.disable_contexts()
    assert ureg.Quantity(2, "pulse").m_as("tick") == 2

    with ureg.context("calA"):
        assert ureg.Quantity(2, "pulse").m_as("tick") == 8
        with ureg.context("calB"):
            assert ureg.Quantity(2, "pulse").m_as("tick") == 12
        assert ureg.Quantity(2, "pulse").m_as("tick") == 8
    assert ureg.Quantity(2, "pulse").m_as("tick") == 2
    assert not ureg._active_ctx
