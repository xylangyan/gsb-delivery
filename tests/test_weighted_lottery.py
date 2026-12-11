"""Tests for the eligibility-aware weighted lottery (``eligible_only`` mode).

Covers the material-routing requirements:

- draws are consumed only when a branch is actually processable;
- previews (``enabled_events``) and "cannot process" reports never consume draws;
- weights are renormalized over the processable branches;
- each machine instance owns an independent random sequence (sync and async);
- parallel charts: multi-target combos, common-region look-ahead through
  determined eventless exits, and per-instance draw statistics.
"""

from collections import Counter
from inspect import isawaitable

import pytest
from statemachine.contrib.weighted import WeightedLottery
from statemachine.contrib.weighted import WeightedTransitionList
from statemachine.contrib.weighted import to
from statemachine.contrib.weighted import weighted_transitions
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import TransitionNotAllowed

from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


async def _awaited(value):
    if isawaitable(value):
        return await value
    return value


class _AsyncNoopListener:
    """No-op async listener that forces AsyncEngine selection."""

    async def on_enter_state(self, **kwargs): ...


def build_routing_chart(seed=None, base=StateChart):
    """快速/深核/人工 lanes with weights 1/6/1: deep needs a note, manual needs staff."""
    lottery = WeightedLottery(seed=seed)

    class MaterialRouting(base):
        pending = State(initial=True)
        quick_lane = State()
        deep_check = State()
        manual_desk = State()

        route = weighted_transitions(
            pending,
            to(quick_lane, 1, cond="lane_open"),
            to(deep_check, 6, cond="has_note"),
            to(manual_desk, 1, cond="on_duty"),
            lottery=lottery,
        )
        finish = quick_lane.to(pending) | deep_check.to(pending) | manual_desk.to(pending)

        lane_open = True
        has_note = False
        on_duty = True

    return MaterialRouting, lottery


def build_review_board(deep_exit=None, seed=None):
    """Parallel board: left region reviews, right region signs off.

    ``deep_exit`` controls the determined eventless exit of ``deep_checked``:
    ``None`` (no exit), ``"out"`` (leaves the common region), ``"in"`` (lands on a
    qualified state of the region, which itself exits the common region).
    """
    lottery = WeightedLottery(seed=seed)

    class ReviewBoard(StateChart):
        class processing(State.Parallel):
            class review(State.Compound):
                pending_review = State(initial=True)
                quick_checked = State()
                deep_checked = State()
                if deep_exit == "in":
                    reviewed = State()

            class delivery(State.Compound):
                pending_receipt = State(initial=True)
                signed = State()

        returned = State(final=True)

        approve = weighted_transitions(
            processing.review.pending_review,
            to(
                (processing.review.quick_checked, processing.delivery.signed),
                3,
                cond="quick_ok",
            ),
            to(
                (processing.review.deep_checked, processing.delivery.signed),
                6,
                cond="deep_ok",
            ),
            lottery=lottery,
        )
        seal = processing.review.pending_review.to(returned)
        ship = processing.delivery.pending_receipt.to(returned)
        redo = (
            processing.review.quick_checked.to(processing.review.pending_review)
            | processing.review.deep_checked.to(processing.review.pending_review)
            | processing.delivery.signed.to(processing.delivery.pending_receipt)
        )

        if deep_exit == "out":
            processing.review.deep_checked.to(returned)
        elif deep_exit == "in":
            processing.review.deep_checked.to(processing.review.reviewed)
            processing.review.reviewed.to(returned)
            processing.review.reviewed.to(processing.review.pending_review, event="redo")

        quick_ok = True
        deep_ok = True

        def __init__(self, *args, **kwargs):
            self.log = []
            super().__init__(*args, **kwargs)

        def on_approve(self):
            self.log.append("approved")

    return ReviewBoard, lottery


class TestSimpleRouting:
    def test_preview_does_not_consume_draws(self, monkeypatch):
        """预看当前有没有可办分支,但不消耗实际随机名额."""
        MaterialRouting, lottery = build_routing_chart()
        sm = MaterialRouting()

        # deep_check needs a note (has_note=False): quick and manual are available
        assert "route" in [e.id for e in sm.enabled_events()]
        assert lottery.draws(sm) == 0
        assert lottery.last_weight(sm) is None
        assert lottery.last_branch(sm) is None

        # First legal draw 0.6 with only quick (1) and manual (1) eligible -> manual
        monkeypatch.setattr(lottery, "_roll", lambda state: 0.6)
        sm.send("route")
        assert set(sm.configuration_values) == {"manual_desk"}
        assert lottery.draws(sm) == 1
        assert lottery.last_weight(sm) == 1
        assert lottery.last_branch(sm) == 2

    def test_no_eligible_branch_stays_pending_and_keeps_the_draw(self, monkeypatch):
        """无合格分支的一单仍待核,不消耗抽签;下一次 0.1 应入快速."""
        MaterialRouting, lottery = build_routing_chart()
        sm = MaterialRouting()
        sm.lane_open = False
        sm.on_duty = False

        sm.send("route")  # nothing processable: the order stays pending
        assert set(sm.configuration_values) == {"pending"}
        assert lottery.draws(sm) == 0
        assert "route" not in [e.id for e in sm.enabled_events()]
        assert lottery.draws(sm) == 0

        sm.lane_open = True
        monkeypatch.setattr(lottery, "_roll", lambda state: 0.1)
        sm.send("route")
        assert set(sm.configuration_values) == {"quick_lane"}
        assert lottery.draws(sm) == 1
        assert lottery.last_weight(sm) == 1
        assert lottery.last_branch(sm) == 0

    def test_state_machine_reports_not_allowed_without_consuming(self):
        """无法办理的报告(TransitionNotAllowed)不应使用实际随机名额."""
        MaterialRoutingSM, lottery = build_routing_chart(base=StateMachine)
        sm = MaterialRoutingSM()
        sm.lane_open = False
        sm.on_duty = False

        with pytest.raises(TransitionNotAllowed):
            sm.send("route")
        assert sm.configuration == {MaterialRoutingSM.pending}
        assert lottery.draws(sm) == 0

    def test_renormalized_distribution_over_eligible_branches(self):
        """Deep lane closed: the 1:1 quick/manual split is renormalized to 50/50."""
        MaterialRouting, lottery = build_routing_chart(seed=42)
        sm = MaterialRouting()

        counts = Counter()
        iterations = 2000
        for _ in range(iterations):
            sm.send("route")
            counts[next(iter(sm.configuration_values))] += 1
            sm.send("finish")

        assert counts["deep_check"] == 0
        assert abs(counts["quick_lane"] / iterations - 0.50) < 0.05
        assert abs(counts["manual_desk"] / iterations - 0.50) < 0.05
        assert lottery.draws(sm) == iterations

    def test_full_distribution_when_all_branches_eligible(self):
        MaterialRouting, lottery = build_routing_chart(seed=42)
        sm = MaterialRouting()
        sm.has_note = True

        counts = Counter()
        iterations = 2000
        for _ in range(iterations):
            sm.send("route")
            counts[next(iter(sm.configuration_values))] += 1
            sm.send("finish")

        assert abs(counts["quick_lane"] / iterations - 0.125) < 0.05
        assert abs(counts["deep_check"] / iterations - 0.75) < 0.05
        assert abs(counts["manual_desk"] / iterations - 0.125) < 0.05


class TestPreviewOnBothEngines:
    async def test_preview_never_touches_the_instance_sequence(self, sm_runner):
        MaterialRouting, lottery = build_routing_chart(seed=11)
        sm = await sm_runner.start(MaterialRouting)
        sm2 = await sm_runner.start(MaterialRouting)

        enabled = await _awaited(sm.enabled_events())
        assert "route" in [e.id for e in enabled]
        assert lottery.draws(sm) == 0

        # The previewed machine and the fresh machine draw the same first value.
        await sm_runner.send(sm, "route")
        await sm_runner.send(sm2, "route")
        assert set(sm.configuration_values) == set(sm2.configuration_values)
        assert lottery.draws(sm) == 1
        assert lottery.draws(sm2) == 1


class TestTwoMachines:
    async def test_instances_do_not_borrow_each_others_sequence(self, sm_runner):
        """两台机器的实际动作可查,一台处理未结束也不借用另一台的可用路径."""
        lottery = WeightedLottery(seed=7)

        class Routing(StateChart):
            pending = State(initial=True)
            quick_lane = State()
            deep_check = State()
            manual_desk = State()

            route = weighted_transitions(
                pending,
                to(quick_lane, 1),
                to(deep_check, 6),
                to(manual_desk, 1),
                lottery=lottery,
            )
            finish = quick_lane.to(pending) | deep_check.to(pending) | manual_desk.to(pending)

            def __init__(self, *args, **kwargs):
                self.actions = []
                super().__init__(*args, **kwargs)

            def on_route(self):
                self.actions.append("routed")

        sm1 = await sm_runner.start(Routing)
        sm2 = await sm_runner.start(Routing)

        await sm_runner.send(sm1, "route")
        first_of_sm1 = set(sm1.configuration_values)
        await sm_runner.send(sm1, "finish")
        await sm_runner.send(sm1, "route")  # sm1 already consumed two draws

        # sm2 has its own sequence: its first draw matches sm1's first, not its second
        await sm_runner.send(sm2, "route")
        assert set(sm2.configuration_values) == first_of_sm1
        assert lottery.draws(sm1) == 2
        assert lottery.draws(sm2) == 1
        assert sm1.actions == ["routed", "routed"]
        assert sm2.actions == ["routed"]

    async def test_sync_and_async_instances_are_independent(self):
        lottery = WeightedLottery(seed=1)

        class Coin(StateChart):
            pending = State(initial=True)
            side_a = State()
            side_b = State()

            flip = weighted_transitions(pending, (side_a, 1), (side_b, 1), lottery=lottery)
            again = side_a.to(pending) | side_b.to(pending)

        # seed=1 sequence: 0.134 -> side_a, 0.847 -> side_b
        sm_sync = Coin()
        sm_sync.send("flip")
        assert set(sm_sync.configuration_values) == {"side_a"}
        sm_sync.send("again")
        sm_sync.send("flip")
        assert set(sm_sync.configuration_values) == {"side_b"}

        sm_async = Coin(listeners=[_AsyncNoopListener()])
        await sm_async.activate_initial_state()
        await sm_async.send("flip")
        # The async machine starts its own sequence: side_a, not sm_sync's side_b
        assert set(sm_async.configuration_values) == {"side_a"}
        assert lottery.draws(sm_sync) == 2
        assert lottery.draws(sm_async) == 1


class TestAsyncGuards:
    async def test_async_guard_is_rejected_with_a_clear_error(self, sm_runner):
        lottery = WeightedLottery(seed=1)

        class AsyncGuarded(StateChart):
            s1 = State(initial=True)
            s2 = State()
            s3 = State()

            go = weighted_transitions(s1, to(s2, 1, cond="ok"), (s3, 1), lottery=lottery)
            back = s2.to(s1) | s3.to(s1)

            async def ok(self):
                return True

        sm = await sm_runner.start(AsyncGuarded)
        with pytest.raises(InvalidDefinition, match="async guards"):
            await sm_runner.send(sm, "go")


class TestParallelBoard:
    def test_first_draw_runs_deep_check_and_signoff(self, monkeypatch):
        """批准的快核加签收票权是 3,深核加签收是 6;第一次 0.6 应入深核和签收."""
        ReviewBoard, lottery = build_review_board()
        sm = ReviewBoard()

        monkeypatch.setattr(lottery, "_roll", lambda state: 0.6)
        sm.send("approve")

        assert set(sm.configuration_values) == {
            "processing",
            "review",
            "deep_checked",
            "delivery",
            "signed",
        }
        assert sm.log == ["approved"]
        assert lottery.draws(sm) == 1
        assert lottery.last_weight(sm) == 6
        assert lottery.last_branch(sm) == 1

    def test_no_processable_combo_neither_side_moves_and_no_draw(self):
        """左区只剩会离开共同区域的动作为可选时,两边都不生效,不消耗抽签."""
        ReviewBoard, lottery = build_review_board()
        sm = ReviewBoard()
        sm.quick_ok = False
        sm.deep_ok = False

        sm.send("approve")
        assert set(sm.configuration_values) == {
            "processing",
            "review",
            "pending_review",
            "delivery",
            "pending_receipt",
        }
        assert sm.log == []
        assert lottery.draws(sm) == 0

        # The region-exiting actions still work on their own events
        sm.send("seal")
        assert set(sm.configuration_values) == {"returned"}

        sm2 = ReviewBoard()
        sm2.send("ship")
        assert set(sm2.configuration_values) == {"returned"}

    def test_deep_exit_leaving_the_common_region_blocks_the_combo(self, monkeypatch):
        """深核的无事件出口离开共同区域时,同样 0.6 也只能选快核配签收."""
        ReviewBoard, lottery = build_review_board(deep_exit="out")
        sm = ReviewBoard()

        monkeypatch.setattr(lottery, "_roll", lambda state: 0.6)
        sm.send("approve")

        assert set(sm.configuration_values) == {
            "processing",
            "review",
            "quick_checked",
            "delivery",
            "signed",
        }
        assert lottery.last_weight(sm) == 3
        assert lottery.last_branch(sm) == 0

    def test_deep_exit_landing_in_region_keeps_the_combo(self, monkeypatch):
        """无事件的落点是本区合格状态时,深核组合重新有效.

        The deep combo fires, the register action runs, and the determined
        eventless exits then cascade the whole item out of the common region.
        """
        ReviewBoard, lottery = build_review_board(deep_exit="in")
        sm = ReviewBoard()

        monkeypatch.setattr(lottery, "_roll", lambda state: 0.6)
        sm.send("approve")

        # deep+sign happened, then the chart's determined eventless exits
        # returned the whole item (整体退件)
        assert set(sm.configuration_values) == {"returned"}
        assert sm.log == ["approved"]
        assert lottery.last_weight(sm) == 6
        assert lottery.draws(sm) == 1
        # The register action itself does not change the conditions
        assert sm.quick_ok is True
        assert sm.deep_ok is True

    def test_guarded_eventless_exit_is_not_determined(self, monkeypatch):
        """A guarded eventless exit is not fixed by the chart: the combo stays valid."""
        lottery = WeightedLottery(seed=0)

        class GuardedExitBoard(StateChart):
            class processing(State.Parallel):
                class review(State.Compound):
                    pending_review = State(initial=True)
                    quick_checked = State()
                    deep_checked = State()

                class delivery(State.Compound):
                    pending_receipt = State(initial=True)
                    signed = State()

            returned = State(final=True)

            approve = weighted_transitions(
                processing.review.pending_review,
                to((processing.review.quick_checked, processing.delivery.signed), 3),
                to((processing.review.deep_checked, processing.delivery.signed), 6),
                lottery=lottery,
            )
            redo = (
                processing.review.quick_checked.to(processing.review.pending_review)
                | processing.review.deep_checked.to(processing.review.pending_review)
                | processing.delivery.signed.to(processing.delivery.pending_receipt)
            )
            ship = processing.delivery.pending_receipt.to(returned)
            processing.review.deep_checked.to(returned, cond="leave")

            leave = False

        sm = GuardedExitBoard()
        monkeypatch.setattr(lottery, "_roll", lambda state: 0.6)
        sm.send("approve")

        assert set(sm.configuration_values) == {
            "processing",
            "review",
            "deep_checked",
            "delivery",
            "signed",
        }
        assert lottery.last_weight(sm) == 6


class TestLotteryWiring:
    def test_eligible_only_flag_creates_an_internal_lottery(self):
        class FlagRouting(StateChart):
            s1 = State(initial=True)
            s2 = State()

            go = weighted_transitions(s1, (s2, 1), eligible_only=True, seed=5)
            back = s2.to(s1)

            lottery = go.lottery

        assert isinstance(FlagRouting.lottery, WeightedLottery)
        sm = FlagRouting()
        sm.send("go")
        assert set(sm.configuration_values) == {"s2"}
        assert FlagRouting.lottery.draws(sm) == 1

    def test_result_carries_the_lottery(self):
        s1 = State(initial=True)
        s2 = State()
        result = weighted_transitions(s1, (s2, 1), eligible_only=True)
        assert isinstance(result, WeightedTransitionList)
        assert isinstance(result.lottery, WeightedLottery)

    def test_seed_and_lottery_are_mutually_exclusive(self):
        s1 = State(initial=True)
        s2 = State()
        with pytest.raises(ValueError, match="either 'seed' or 'lottery'"):
            weighted_transitions(s1, (s2, 1), seed=1, lottery=WeightedLottery())

    def test_lottery_must_be_a_weighted_lottery(self):
        s1 = State(initial=True)
        s2 = State()
        with pytest.raises(TypeError, match="must be a WeightedLottery"):
            weighted_transitions(s1, (s2, 1), lottery=object())  # type: ignore[arg-type]

    def test_lottery_cannot_be_bound_twice(self):
        lottery = WeightedLottery()
        s1 = State(initial=True)
        s2 = State()
        weighted_transitions(s1, (s2, 1), lottery=lottery)
        with pytest.raises(ValueError, match="already bound"):
            weighted_transitions(s1, (s2, 1), lottery=lottery)

    def test_empty_multi_target_is_rejected(self):
        s1 = State(initial=True)
        with pytest.raises(ValueError, match="at least one State"):
            weighted_transitions(s1, ([], 1), eligible_only=True)

    def test_multi_target_elements_must_be_states(self):
        s1 = State(initial=True)
        s2 = State()
        with pytest.raises(TypeError, match="first element must be a State"):
            weighted_transitions(s1, ([s2, "not_a_state"], 1), eligible_only=True)

    def test_list_target_builds_a_single_multi_target_transition(self):
        s1 = State(initial=True)
        s2 = State()
        s3 = State()
        result = weighted_transitions(s1, ([s2, s3], 1), eligible_only=True)
        assert len(result) == 1
        assert result[0].targets == [s2, s3]

    def test_to_helper_accepts_a_target_tuple(self):
        s1 = State()
        s2 = State()
        assert to((s1, s2), 3) == ((s1, s2), 3, {})


class TestDefaultModeUnaffected:
    def test_default_mode_has_no_lottery_attached(self):
        s1 = State(initial=True)
        s2 = State()
        result = weighted_transitions(s1, (s2, 1))
        assert getattr(result, "lottery", None) is None

    def test_default_mode_still_selects_by_weight(self):
        class OldRouting(StateChart):
            s1 = State(initial=True)
            s2 = State()
            s3 = State()

            go = weighted_transitions(s1, (s2, 100), (s3, 1), seed=0)
            back = s2.to(s1) | s3.to(s1)

        sm = OldRouting()
        sm.send("go")
        assert set(sm.configuration_values) == {"s2"}

    def test_default_mode_supports_multi_target(self):
        class OldParallel(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    b1 = State()

                class r2(State.Compound):
                    a2 = State(initial=True)
                    b2 = State()

            done = State(final=True)

            go = weighted_transitions(p.r1.a1, ([p.r1.b1, p.r2.b2], 1), seed=3)
            back = p.r1.b1.to(p.r1.a1) | p.r2.b2.to(p.r2.a2)
            skip = p.r2.a2.to(p.r2.b2)
            finish = p.to(done)

        sm = OldParallel()
        sm.send("go")
        assert {"b1", "b2"} <= set(sm.configuration_values)
