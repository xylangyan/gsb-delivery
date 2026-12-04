import pytest

from ordered_set import OrderedSet
from ordered_set.forwarding import (
    BlockGroup,
    DeliveryBlock,
    ForwardPlanner,
    NoForwardPlan,
    Receipt,
    SourcePosition,
    WorkOrder,
    plan_forwarding,
)


def test_worked_example():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    jia = Receipt("甲", ["x", "y"], before=[("y", "x")])
    yi = Receipt("乙", ["z", "y"], before=[("y", "z")], sources={"z": ("R", 0)})
    plan = ForwardPlanner(WorkOrder([P, Q, R]), [jia, yi]).plan()
    assert plan.block_order == ("Q", "R", "P")
    assert plan.positions == (0, 1, 2)
    assert list(plan.warehouse) == ["y", "x", "z"]
    assert plan.sources == {
        "y": SourcePosition("Q", 0),
        "x": SourcePosition("Q", 1),
        "z": SourcePosition("R", 0),
    }
    assert plan.display == {"甲": ["y", "x"], "乙": ["y", "z"]}


def test_swap_blocks_breaks_signed_source():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    jia = Receipt("甲", ["x", "y"], before=[("y", "x")])
    yi = Receipt("乙", ["z", "y"], before=[("y", "z")], sources={"z": ("R", 0)})
    planner = ForwardPlanner(WorkOrder([P, Q, R]), [jia, yi])
    assert planner.verify(["Q", "R", "P"])
    assert not planner.verify(["Q", "P", "R"])
    conflict = planner.check_order(["Q", "P", "R"])[0]
    assert conflict.kind == "source-preempted"
    assert conflict.preempting_block == "P"
    assert conflict.preempting_position == 1


def test_extra_order_lock_makes_it_impossible():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    receipts = [
        Receipt("甲", ["x", "y"], before=[("y", "x")]),
        Receipt("乙", ["z", "y"], before=[("y", "z")], sources={"z": ("R", 0)}),
        Receipt("丙", ["z", "x"], before=[("z", "x")]),
    ]
    with pytest.raises(NoForwardPlan):
        ForwardPlanner(WorkOrder([P, Q, R]), receipts).plan()


def test_each_receipt_alone_is_possible():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    receipts = [
        Receipt("甲", ["x", "y"], before=[("y", "x")]),
        Receipt("乙", ["z", "y"], before=[("y", "z")], sources={"z": ("R", 0)}),
        Receipt("丙", ["z", "x"], before=[("z", "x")]),
    ]
    for receipt in receipts:
        assert ForwardPlanner(WorkOrder([P, Q, R]), [receipt]).plan()


def test_lowest_cost_and_tie_break():
    A = DeliveryBlock("A", ["a"])
    B = DeliveryBlock("B", ["b"])
    work_order = WorkOrder(
        [A, B],
        positions=[0, 1],
        legal_positions={"A": (0, 1), "B": (0,)},
        position_costs={"A": {0: 1, 1: 3}, "B": {0: 2}},
    )
    plan = ForwardPlanner(work_order).plan()
    assert plan.block_order == ("B", "A")
    assert plan.positions == (0, 1)
    assert plan.cost == 5


def test_equal_cost_tie_follows_work_order():
    A = DeliveryBlock("A", ["a"])
    B = DeliveryBlock("B", ["b"])
    plan = ForwardPlanner(WorkOrder([B, A])).plan()
    assert plan.block_order == ("B", "A")


def test_group_travels_in_original_order():
    A = DeliveryBlock("A", ["a"])
    B = DeliveryBlock("B", ["b"])
    C = DeliveryBlock("C", ["c"])
    work_order = WorkOrder(
        [A, B, C],
        legal_positions={"A": (0, 2), "B": (1,), "C": (0, 1, 2)},
        groups=[BlockGroup(("B", "A"))],
    )
    plan = ForwardPlanner(work_order).plan()
    assert plan.block_order == ("A", "B", "C")
    assert plan.positions == (0, 1, 2)


def test_view_uses_intersection_of_warehouse_order():
    A = DeliveryBlock("A", ["a", "c"])
    B = DeliveryBlock("B", ["b", "a"])
    receipt = Receipt("r", ["a", "b", "c"])
    plan = ForwardPlanner(WorkOrder([A, B]), [receipt]).plan()
    assert list(plan.view("r")) == ["a", "c", "b"]
    assert isinstance(plan.view("r"), OrderedSet)


def test_plan_output_repr():
    plan = plan_forwarding(WorkOrder([DeliveryBlock("A", ["a"])]), [])
    assert plan.block_order == ("A",)
    assert plan.cost == 0
    assert plan.warehouse == OrderedSet(["a"])
    assert plan.to_dict()["views"] == {}


def test_string_validation():
    with pytest.raises(TypeError):
        DeliveryBlock("A", ["ok", 3])
    with pytest.raises(TypeError):
        Receipt("r", ["ok", 3])


def test_unused_slots_are_skipped():
    A = DeliveryBlock("A", ["a"])
    B = DeliveryBlock("B", ["b"])
    work_order = WorkOrder(
        [A, B],
        positions=[0, 1, 2],
        legal_positions={"A": (0,), "B": (2,)},
    )
    plan = ForwardPlanner(work_order).plan()
    assert plan.block_order == ("A", "B")
    assert plan.positions == (0, 2)


def test_exact_signed_view_is_reproduced():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    receipt = Receipt("r", ["z", "x"], exact_view=True)
    plan = ForwardPlanner(WorkOrder([P, Q, R]), [receipt]).plan()
    assert list(plan.view("r")) == ["z", "x"]
    assert plan.block_order == ("R", "P", "Q")


def test_duplicate_occurrence_source_must_be_first():
    block = DeliveryBlock("B", ["a", "a", "b"])
    receipt = Receipt("r", ["a", "b"], sources={"a": ("B", 2)})
    planner = ForwardPlanner(WorkOrder([block]), [receipt])
    conflicts = planner.explain()
    assert conflicts[0]["kind"] == "source-preempted"
    assert conflicts[0]["preempting_block"] == "B"
    assert conflicts[0]["preempting_position"] == 0
    assert planner.check_order(["B"])[0].kind == "source-preempted"


def test_impossible_group_reports_no_legal_position():
    A = DeliveryBlock("A", ["a"])
    B = DeliveryBlock("B", ["b"])
    C = DeliveryBlock("C", ["c"])
    work_order = WorkOrder(
        [A, B, C],
        legal_positions={"A": (0,), "B": (2,), "C": (1,)},
        groups=[BlockGroup(("A", "B"))],
    )
    with pytest.raises(NoForwardPlan):
        ForwardPlanner(work_order).plan()


def test_signed_source_can_choose_an_early_block():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    jia = Receipt("甲", ["x", "y"], before=[("y", "x")])
    yi = Receipt("乙", ["z", "y"], before=[("y", "z")], sources={"z": ("P", 1)})
    plan = ForwardPlanner(WorkOrder([P, Q, R]), [jia, yi]).plan()
    assert plan.block_order == ("Q", "P", "R")
    assert plan.sources["z"] == SourcePosition("P", 1)


def test_block_cycle_is_reported():
    A = DeliveryBlock("A", ["a", "b"])
    B = DeliveryBlock("B", ["b", "a"])
    r1 = Receipt("r1", ["a", "b"], sources={"a": ("A", 0)})
    r2 = Receipt("r2", ["a", "b"], sources={"b": ("B", 0)})
    with pytest.raises(NoForwardPlan) as excinfo:
        ForwardPlanner(WorkOrder([A, B]), [r1, r2]).plan()
    assert any(c["kind"] == "block-cycle" for c in excinfo.value.explain())


def test_explain_source_preemption_for_order_check():
    block = DeliveryBlock("A", ["x", "z"])
    later = DeliveryBlock("B", ["z", "y"])
    receipt = Receipt("r", ["z", "y"], sources={"z": ("B", 0)})
    planner = ForwardPlanner(WorkOrder([block, later]), [receipt])
    assert planner.verify(["A", "B"]) is False
    conflict = planner.check_order(["A", "B"])[0]
    assert conflict.block == "B"
    assert conflict.position == 0
    assert conflict.preempting_block == "A"
    assert conflict.preempting_position == 1


def test_symmetry_pruning_keeps_distinct_assignments():
    A = DeliveryBlock("A", ["x", "y"])
    B = DeliveryBlock("B", ["x", "y"])
    work_order = WorkOrder(
        [A, B],
        positions=[0, 1],
        position_costs={"A": {0: 5, 1: 1}, "B": {0: 1, 1: 5}},
    )
    plan = ForwardPlanner(work_order).plan()
    assert plan.block_order == ("B", "A")
    assert plan.cost == 2


def test_many_identical_blocks_share_a_short_plan():
    blocks = [DeliveryBlock("B%d" % i, ["a", "b", "c"]) for i in range(12)]
    receipts = [Receipt("r%d" % i, ["a", "b"], before=[("a", "b")]) for i in range(3)]
    plan = ForwardPlanner(WorkOrder(blocks), receipts).plan()
    assert plan.block_order == tuple(block.block_id for block in blocks)
    assert list(plan.warehouse) == ["a", "b", "c"]
    assert plan.display == {"r0": ["a", "b"], "r1": ["a", "b"], "r2": ["a", "b"]}


def test_group_contiguity_is_checked_by_verifier():
    A = DeliveryBlock("A", ["a"])
    B = DeliveryBlock("B", ["b"])
    C = DeliveryBlock("C", ["c"])
    planner = ForwardPlanner(WorkOrder([A, B, C], groups=[["A", "B"]]))
    assert planner.verify(["A", "B", "C"])
    assert not planner.verify(["A", "C", "B"])
    assert any(
        conflict.kind == "group-not-contiguous"
        for conflict in planner.check_order(["A", "C", "B"])
    )


def test_forwarding_api_is_available_from_package_root():
    import ordered_set

    assert ordered_set.forwarding.plan_forwarding is plan_forwarding
    assert ordered_set.WorkOrder is WorkOrder
    assert ordered_set.Receipt is Receipt
    assert ordered_set.plan_forwarding is plan_forwarding


def test_view_report_combines_display_and_origin():
    P = DeliveryBlock("P", ["x", "z"])
    Q = DeliveryBlock("Q", ["y", "x"])
    R = DeliveryBlock("R", ["z", "y"])
    jia = Receipt("甲", ["x", "y"], before=[("y", "x")])
    yi = Receipt("乙", ["z", "y"], before=[("y", "z")], sources={"z": ("R", 0)})
    plan = ForwardPlanner(WorkOrder([P, Q, R]), [jia, yi]).plan()
    report = plan.view_report("乙")
    assert report["display"] == ["y", "z"]
    assert report["sources"] == {
        "y": SourcePosition("Q", 0),
        "z": SourcePosition("R", 0),
    }
    assert plan.first_seen_positions["乙"] == report["sources"]
