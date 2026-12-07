# frozen_string_literal: true

require_relative "test_helper"

class PlannerTest < Minitest::Test
  def test_core_ticket_returns_optimal_ACB_plan_on_cheapest_tie_broken_window
    wo = load_fixture("gsb1109-60178-core.json")
    result = Dispatch::Planner.new(wo).exhaustive

    assert result.feasible?
    plan = result.plan
    assert_equal %w[A C B], plan.sequence
    assert_equal 6, plan.cost
    assert_equal({ "G-AC" => "W2", "B" => "W2" }, plan.assignments)
    # W2 and W3 tie at 6; approval order picks W2 (approval_index 1 < 2).
    assert_equal "W2", wo.window(plan.window_for_item("A")).id
    assert plan.receipt_complete?
  end

  def test_full_ticket_with_mandatory_D_has_no_feasible_plan
    wo = load_fixture("gsb1109-60178.json")
    result = Dispatch::Planner.new(wo).exhaustive

    assert !result.feasible?
    assert_equal 0, result.feasible_sequence_count
    assert result.sequences_evaluated >= 1
  end

  def test_tie_break_prefers_approval_sheet_original_sequence
    wo = Dispatch::WorkOrder.new({
      "ticket" => "TIE", "cost_mode" => "flat",
      "windows" => [
        { "id" => "WA", "label" => "a", "cost" => 5, "approval_index" => 0 },
        { "id" => "WB", "label" => "b", "cost" => 5, "approval_index" => 1 }
      ],
      "items" => [
        { "id" => "X", "approval_index" => 0, "requested" => "x.txt", "body" => "x", "receipt" => "x.txt" },
        { "id" => "Y", "approval_index" => 1, "requested" => "y.txt", "body" => "y", "receipt" => "y.txt" }
      ]
    })
    result = Dispatch::Planner.new(wo).exhaustive
    assert result.feasible?
    # Both orders are feasible (unrelated names); the approval-order sequence
    # [X,Y] wins the equal-cost tie via lexicographic approval indices.
    assert_equal %w[X Y], result.plan.sequence
    assert_equal "WA", result.plan.assignments.values.first
  end

  def test_group_members_stay_contiguous_and_constraints_are_enforced
    wo = Dispatch::WorkOrder.new({
      "ticket" => "GROUP", "cost_mode" => "flat",
      "windows" => [{ "id" => "W", "label" => "w", "cost" => 1, "approval_index" => 0 }],
      "groups" => [{ "id" => "G1", "member_ids" => %w[P Q], "approval_index" => 0 }],
      "constraints" => [{ "kind" => "before", "before_id" => "Q", "after_id" => "R" }],
      "items" => [
        { "id" => "P", "approval_index" => 0, "requested" => "p.txt", "body" => "p", "group_id" => "G1" },
        { "id" => "Q", "approval_index" => 1, "requested" => "q.txt", "body" => "q", "group_id" => "G1" },
        { "id" => "R", "approval_index" => 2, "requested" => "r.txt", "body" => "r" }
      ]
    })
    result = Dispatch::Planner.new(wo).exhaustive
    assert result.feasible?
    sequence = result.plan.sequence
    # G1 block is contiguous; Q before R holds.
    assert_includes sequence.each_cons(2).map(&:to_a), %w[P Q]
    assert sequence.index("Q") < sequence.index("R")
  end

  def test_per_block_cost_sums_each_block_window_fee
    wo = Dispatch::WorkOrder.new({
      "ticket" => "PERBLOCK", "cost_mode" => "per_block",
      "windows" => [
        { "id" => "cheap", "label" => "c", "cost" => 2, "approval_index" => 0 },
        { "id" => "pricey", "label" => "p", "cost" => 9, "approval_index" => 1 }
      ],
      "items" => [
        { "id" => "X", "approval_index" => 0, "requested" => "x.txt", "body" => "x" },
        { "id" => "Y", "approval_index" => 1, "requested" => "y.txt", "body" => "y" }
      ]
    })
    result = Dispatch::Planner.new(wo).exhaustive
    assert_equal 4, result.plan.cost
    assert_equal({ "X" => "cheap", "Y" => "cheap" }, result.plan.assignments)
  end

  def test_work_order_rejects_absolute_and_dotdot_names
    assert_raises(Dispatch::WorkOrderError) do
      Dispatch::WorkOrder.new({ "ticket" => "BAD", "windows" => [], "items" => [
        { "id" => "X", "requested" => "/etc/passwd", "body" => "" }
      ] })
    end
    assert_raises(Dispatch::WorkOrderError) do
      Dispatch::WorkOrder.new({ "ticket" => "BAD", "windows" => [], "items" => [
        { "id" => "X", "requested" => "../escape.txt", "body" => "" }
      ] })
    end
  end
end
