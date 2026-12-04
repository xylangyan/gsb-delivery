"""Regression coverage for declarative handler handoff across emitter switches.

The scenario mirrors the construction-time contract for `pyee.cls.evented`:

* A parent level registers its declarations on the temporary emitter created by
  parent construction, so an explicit emit made by the child constructor to
  that emitter is handled during construction.
* When the child switches to a final emitter that already carries an external
  observer, the parent declarations follow (parent first, child second) onto
  the final emitter and the temporary emitter keeps only its own external
  observer.
* A further derived layer may reuse the completed instance's emitter as its
  own initial emitter and then switch again before failing; every callback the
  unfinished construction added is rolled back, while external observers and
  the completed instance's registrations survive.
* Re-entrant emission of the same event during construction must not be
  amplified by registration handover.
"""

import pytest

from pyee import EventEmitter
from pyee.cls import evented, on


class ConstructionBoom(RuntimeError):
    pass


def test_evented_inheritance_handoff_order_identity_and_cleanup():
    trace: list[tuple[str, object]] = []

    def record(name: str):
        def _record(*args: object) -> None:
            trace.append((name, args))

        return _record

    e0 = EventEmitter()
    e1 = EventEmitter()
    e2 = EventEmitter()

    ext0 = record("ext0")
    ext1 = record("ext1")
    ext2 = record("ext2")
    e0.on("work", ext0)
    e1.on("work", ext1)
    e2.on("work", ext2)

    @evented
    class Parent:
        def __init__(self) -> None:
            self.event_emitter = e0

        @on("work")
        def parent_work(self, item: object) -> None:
            trace.append(("parent", (self, item)))

    @evented
    class Child(Parent):
        def __init__(self) -> None:
            super().__init__()
            # Parent declarations must already be live on the temporary E0.
            self.event_emitter.emit("work", "during-e0")
            # Switch to the final emitter carrying an external observer.
            self.event_emitter = e1

        @on("work")
        def child_work(self, item: object) -> None:
            trace.append(("child", (self, item)))

    child = Child()

    # The explicit in-construction E0 event is seen by E0's external observer
    # and by the parent declaration bound to the child instance, once each.
    assert [name for name, _args in trace] == ["ext0", "parent"]
    assert trace[0] == ("ext0", ("during-e0",))
    assert trace[1] == ("parent", (child, "during-e0"))

    trace.clear()
    e1.emit("work", "after-e1")

    # Final emitter order: pre-existing external observer, parent, child.
    assert [name for name, _args in trace] == ["ext1", "parent", "child"]
    assert trace[1] == ("parent", (child, "after-e1"))
    assert trace[2] == ("child", (child, "after-e1"))

    # The temporary E0 retains only its original external observer.
    trace.clear()
    e0.emit("work", "after-e0")
    assert [name for name, _args in trace] == ["ext0"]
    assert e0.listeners("work") == [ext0]
    final_listeners = e1.listeners("work")
    assert len(final_listeners) == 3
    assert final_listeners[0] is ext1

    # A third layer reuses E1 as its initial emitter, switches to E2 and fails.
    before_e1 = list(e1.listeners("work"))

    @evented
    class Grandchild(Child):
        def __init__(self) -> None:
            super().__init__()
            self.event_emitter = e1
            self.event_emitter = e2
            raise ConstructionBoom("boom")

    with pytest.raises(ConstructionBoom):
        Grandchild()

    # The failed construction's temporary callbacks are gone everywhere.
    assert e2.listeners("work") == [ext2]
    assert e0.listeners("work") == [ext0]
    assert e1.listeners("work") == before_e1

    # The completed instance and the external observer on shared E1 still work,
    # with handlers still bound to the completed child instance.
    trace.clear()
    e1.emit("work", "post-fail")
    assert [name for name, _args in trace] == ["ext1", "parent", "child"]
    assert trace[1] == ("parent", (child, "post-fail"))
    assert trace[2] == ("child", (child, "post-fail"))

    trace.clear()
    e2.emit("work", "e2-probe")
    assert [name for name, _args in trace] == ["ext2"]


def test_evented_handoff_does_not_duplicate_reentrant_same_event():
    trace: list[tuple[str, object, int]] = []
    emitter = EventEmitter()

    @evented
    class ReParent:
        def __init__(self) -> None:
            self.event_emitter = emitter

        @on("ping")
        def re_parent(self, value: int) -> None:
            trace.append(("p", self, value))
            if value == 1:
                # Re-trigger the same event once while still constructing.
                self.event_emitter.emit("ping", 2)

    @evented
    class ReChild(ReParent):
        def __init__(self) -> None:
            super().__init__()
            self.event_emitter.emit("ping", 1)
            self.event_emitter = emitter

        @on("ping")
        def re_child(self, value: int) -> None:
            trace.append(("c", self, value))

    instance = ReChild()

    # Construction-time re-entrant trigger yields exactly the two parent calls
    # implied by the user code; the child declaration is registered later.
    assert [(name, value) for name, _self, value in trace] == [
        ("p", 1),
        ("p", 2),
    ]

    trace.clear()
    emitter.emit("ping", 9)

    # After handover each declaration fires exactly once per emit, parent first.
    assert [(name, value) for name, _self, value in trace] == [
        ("p", 9),
        ("c", 9),
    ]
    assert all(bound is instance for _name, bound, _value in trace)
    assert len(emitter.listeners("ping")) == 2


def test_reentrant_same_event_with_switch_handoff_has_no_extra_duplicates():
    e0 = EventEmitter()
    e1 = EventEmitter()
    trace: list[tuple[str, object, str]] = []

    def ext0(item: str) -> None:
        trace.append(("ext0", None, item))

    def ext1(item: str) -> None:
        trace.append(("ext1", None, item))

    e0.on("work", ext0)
    e1.on("work", ext1)

    @evented
    class ReParent:
        def __init__(self) -> None:
            self.event_emitter = e0

        @on("work")
        def parent_work(self, item: str) -> None:
            trace.append(("parent", self, item))
            if item == "first":
                # Re-trigger the same event once on the temporary emitter.
                self.event_emitter.emit("work", "again")

    @evented
    class ReChild(ReParent):
        def __init__(self) -> None:
            super().__init__()
            self.event_emitter.emit("work", "first")
            self.event_emitter = e1

        @on("work")
        def child_work(self, item: str) -> None:
            trace.append(("child", self, item))

    instance = ReChild()

    assert [(name, item) for name, _bound, item in trace] == [
        ("ext0", "first"),
        ("parent", "first"),
        ("ext0", "again"),
        ("parent", "again"),
    ]

    trace.clear()
    e1.emit("work", "final")
    assert [(name, item) for name, _bound, item in trace] == [
        ("ext1", "final"),
        ("parent", "final"),
        ("child", "final"),
    ]
    assert all(bound is instance for name, bound, _item in trace if name != "ext1")

    trace.clear()
    e0.emit("work", "later")
    assert [(name, item) for name, _bound, item in trace] == [("ext0", "later")]
    assert len(e1.listeners("work")) == 3
    assert len(e0.listeners("work")) == 1


def test_evented_separate_instances_do_not_share_handover_state():
    e0 = EventEmitter()
    e1 = EventEmitter()
    calls: list[tuple[int, str]] = []

    e0.on("work", lambda *_: calls.append((-1, "ext0")))
    e1.on("work", lambda *_: calls.append((-1, "ext1")))

    @evented
    class Parent:
        def __init__(self, index: int) -> None:
            self.index = index
            self.event_emitter = e0

        @on("work")
        def parent_work(self, item: str) -> None:
            calls.append((self.index, f"parent:{item}"))

    @evented
    class Child(Parent):
        def __init__(self, index: int) -> None:
            super().__init__(index)
            self.event_emitter = e1

        @on("work")
        def child_work(self, item: str) -> None:
            calls.append((self.index, f"child:{item}"))

    first = Child(1)
    second = Child(2)

    calls.clear()
    e1.emit("work", "go")

    # Both instances intentionally share E1 here; each is bound to its own
    # instance and keeps parent-before-child order within the instance.
    assert calls == [
        (-1, "ext1"),
        (1, "parent:go"),
        (1, "child:go"),
        (2, "parent:go"),
        (2, "child:go"),
    ]

    calls.clear()
    e0.emit("work", "go")
    assert calls == [(-1, "ext0")]
    assert first is not second


def test_user_constructor_observer_stays_on_original_emitter():
    e0 = EventEmitter()
    e1 = EventEmitter()
    trace: list[str] = []

    def external(*_args: object) -> None:
        trace.append("external")

    def constructor_observer(*_args: object) -> None:
        trace.append("ctor-observer")

    e0.on("work", external)

    @evented
    class Parent:
        def __init__(self) -> None:
            self.event_emitter = e0
            # An ordinary observer explicitly registered by user constructor
            # code belongs to E0 and must not be migrated or removed.
            self.event_emitter.on("work", constructor_observer)

        @on("work")
        def parent_work(self) -> None:
            trace.append("parent")

    @evented
    class Child(Parent):
        def __init__(self) -> None:
            super().__init__()
            self.event_emitter.emit("work")
            self.event_emitter = e1

        @on("work")
        def child_work(self) -> None:
            trace.append("child")

    Child()

    # The in-construction E0 dispatch also invoked the framework parent once;
    # the handover then removes only that framework binding from E0.
    assert trace == ["external", "ctor-observer", "parent"]
    assert e0.listeners("work") == [external, constructor_observer]

    trace.clear()
    e0.emit("work")
    assert trace == ["external", "ctor-observer"]

    trace.clear()
    e1.emit("work")
    assert trace == ["parent", "child"]


def test_failed_third_construction_spares_completed_shared_emitter_instances():
    e1 = EventEmitter()
    calls: list[tuple[int, str]] = []
    e1.on("work", lambda *_: calls.append((0, "external")))

    @evented
    class Base:
        def __init__(self, index: int) -> None:
            self.index = index
            self.event_emitter = e1

        @on("work")
        def base_work(self) -> None:
            calls.append((self.index, "base"))

    @evented
    class Derived(Base):
        def __init__(self, index: int, fail: bool = False) -> None:
            super().__init__(index)
            if fail:
                raise ConstructionBoom("after sharing E1")

        @on("work")
        def derived_work(self) -> None:
            calls.append((self.index, "derived"))

    first = Derived(1)
    second = Derived(2)

    with pytest.raises(ConstructionBoom):
        Derived(3, fail=True)

    calls.clear()
    e1.emit("work")

    # The failed instance (index 3) left nothing behind; both completed
    # instances and the external observer still fire, parent before child.
    assert calls == [
        (0, "external"),
        (1, "base"),
        (1, "derived"),
        (2, "base"),
        (2, "derived"),
    ]
    assert all(listener is not None for listener in e1.listeners("work"))
    assert len(e1.listeners("work")) == 5
    assert first is not second
