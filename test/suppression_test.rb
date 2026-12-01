require_relative "test_helper"

class SuppressionTest < Minitest::Test
  def summary
    Rover::DataFrame.new([
      {line: "A", shift: "day", count: 3},
      {line: "A", shift: "night", count: 17},
      {line: "B", shift: "day", count: 8},
      {line: "B", shift: "night", count: 22}
    ])
  end

  def options(overrides = {})
    {
      keys: [:line, :shift],
      value: :count,
      totals: [:line, :shift],
      protect: [{line: "A", shift: "day"}],
      blankable: {
        {line: "A", shift: "day"} => 1,
        {line: "A", shift: "night"} => 1,
        {line: "B", shift: "day"} => 1,
        {line: "B", shift: "night"} => 1
      }
    }.merge(overrides)
  end

  def test_blanks_whole_table_when_margins_public
    plan = Rover::Suppression.plan(summary, **options)
    assert plan.feasible?
    assert_equal 4, plan.blanked.size
    assert_equal 4, plan.loss
  end

  def test_partial_blanking_is_not_enough
    # blanking only A cells leaves A day derivable from B cells and totals
    plan = Rover::Suppression.plan(summary, **options(
      blankable: {
        {line: "A", shift: "day"} => 1,
        {line: "A", shift: "night"} => 1
      }
    ))
    refute plan.feasible?
    assert_equal 1, plan.blockers.size
    assert_equal({"line" => "A", "shift" => "day"}, plan.blockers.first[:cell])
    assert plan.blockers.first[:ranges].any?
    error = assert_raises(Rover::Suppression::Error) { plan.public_table }
    assert_includes error.message, "do not publish"
    assert_raises(Rover::Suppression::Error) { plan.audit_table }
    assert_raises(Rover::Suppression::Error) { plan.blanked }
  end

  def test_public_table
    plan = Rover::Suppression.plan(summary, **options)
    rows = plan.public_table.to_a
    details = rows.select { |r| r["line"] && r["shift"] }
    totals = rows - details
    assert_equal 4, details.size
    assert details.all? { |r| r["count"].nil? }
    assert_equal 4, totals.size
    assert_includes totals, {"line" => "A", "shift" => nil, "count" => 20}
    assert_includes totals, {"line" => "B", "shift" => nil, "count" => 30}
    assert_includes totals, {"line" => nil, "shift" => "day", "count" => 11}
    assert_includes totals, {"line" => nil, "shift" => "night", "count" => 39}
  end

  def test_audit_table_proves_non_uniqueness
    plan = Rover::Suppression.plan(summary, **options)
    rows = plan.audit_table.to_a
    assert_equal ["line=A, shift=day"], rows.map { |r| r["protected_cell"] }.uniq
    w1 = rows.select { |r| r["witness"] == 1 }
    w2 = rows.select { |r| r["witness"] == 2 }
    assert_equal 4, w1.size
    assert_equal 4, w2.size
    counts = [w1, w2].map { |w| w.map { |r| r["protected_count"] }.uniq }
    counts.each { |c| assert_equal 1, c.size }
    refute_equal counts[0], counts[1]
    # each witness respects the published totals
    [w1, w2].each do |w|
      assert_equal 20, w.select { |r| r["line"] == "A" }.sum { |r| r["count"] }
      assert_equal 30, w.select { |r| r["line"] == "B" }.sum { |r| r["count"] }
      assert_equal 11, w.select { |r| r["shift"] == "day" }.sum { |r| r["count"] }
      assert_equal 39, w.select { |r| r["shift"] == "night" }.sum { |r| r["count"] }
      assert w.all? { |r| r["count"] >= 0 }
    end
  end

  def test_history_locks_cell
    plan = Rover::Suppression.plan(summary, **options(
      history: [{name: "W46 sampling", ranges: [{covers: [{line: "A", shift: "day"}], value: 3}]}]
    ))
    refute plan.feasible?
    names = plan.blockers.flat_map { |b| b[:ranges] }.map { |r| r[:name] }
    assert_includes names, "W46 sampling"
    error = assert_raises(Rover::Suppression::Error) { plan.public_table }
    assert_includes error.message, "W46 sampling"
  end

  def test_merged_history_range
    # an old table merged a whole line into one cell; blanking both cells covers it
    plan = Rover::Suppression.plan(summary, **options(
      totals: [],
      blankable: {
        {line: "A", shift: "day"} => 1,
        {line: "A", shift: "night"} => 1
      },
      history: [{name: "line rollup", ranges: [{covers: [{line: "A", shift: "day"}, {line: "A", shift: "night"}], value: 20}]}]
    ))
    assert plan.feasible?
    assert_equal [{"line" => "A", "shift" => "day"}, {"line" => "A", "shift" => "night"}], plan.blanked
    assert_equal 2, plan.loss
  end

  def test_merged_history_range_still_unique
    # blanking only the protected cell is not enough against the merged range
    plan = Rover::Suppression.plan(summary, **options(
      totals: [],
      blankable: {{line: "A", shift: "day"} => 1},
      history: [{name: "line rollup", ranges: [{covers: [{line: "A", shift: "day"}, {line: "A", shift: "night"}], value: 20}]}]
    ))
    refute plan.feasible?
    names = plan.blockers.flat_map { |b| b[:ranges] }.map { |r| r[:name] }
    assert_includes names, "line rollup"
  end

  def test_lowest_loss_plan
    summary = Rover::DataFrame.new([
      {line: "A", shift: "day", count: 3},
      {line: "A", shift: "night", count: 17},
      {line: "B", shift: "day", count: 8},
      {line: "B", shift: "night", count: 22},
      {line: "C", shift: "day", count: 5},
      {line: "C", shift: "night", count: 15}
    ])
    plan = Rover::Suppression.plan(summary,
      keys: [:line, :shift],
      value: :count,
      totals: [:line, :shift],
      protect: [{line: "A", shift: "day"}],
      blankable: {
        {line: "A", shift: "day"} => 1,
        {line: "A", shift: "night"} => 1,
        {line: "B", shift: "day"} => 2,
        {line: "B", shift: "night"} => 1,
        {line: "C", shift: "day"} => 3,
        {line: "C", shift: "night"} => 1
      }
    )
    assert plan.feasible?
    blanked = plan.blanked
    assert_equal 4, blanked.size
    assert_includes blanked, {"line" => "A", "shift" => "day"}
    assert_includes blanked, {"line" => "A", "shift" => "night"}
    assert_includes blanked, {"line" => "B", "shift" => "day"}
    assert_includes blanked, {"line" => "B", "shift" => "night"}
    assert_equal 5, plan.loss
  end

  def test_details_with_partial_history
    summary = Rover::DataFrame.new([
      {line: "A", shift: "day", count: 5},
      {line: "A", shift: "night", count: 7}
    ])
    details = Rover::DataFrame.new([
      {line: "A", shift: "day", station: 1, count: 2},
      {line: "A", shift: "day", station: 2, count: 3},
      {line: "A", shift: "night", station: 1, count: 7}
    ])
    plan = Rover::Suppression.plan(summary,
      keys: [:line, :shift],
      value: :count,
      details: details,
      protect: [{line: "A", shift: "day"}],
      blankable: {{line: "A", shift: "day"} => 1},
      history: [{name: "station sample", ranges: [{covers: [{line: "A", shift: "day", station: 1}], value: 2}]}]
    )
    assert plan.feasible?
    assert_equal [{"line" => "A", "shift" => "day"}], plan.blanked
    rows = plan.audit_table.to_a
    assert_equal 3, rows.select { |r| r["witness"] == 1 }.size
    counts = [1, 2].map do |w|
      rows.select { |r| r["witness"] == w }.map { |r| r["protected_count"] }.uniq
    end
    refute_equal counts[0], counts[1]
  end

  def test_details_must_add_up
    summary = Rover::DataFrame.new([{line: "A", shift: "day", count: 5}])
    details = Rover::DataFrame.new([{line: "A", shift: "day", station: 1, count: 2}])
    assert_raises(ArgumentError) do
      Rover::Suppression.plan(summary,
        keys: [:line, :shift],
        value: :count,
        details: details,
        protect: [{line: "A", shift: "day"}]
      )
    end
  end

  def test_history_must_match_details
    assert_raises(ArgumentError) do
      Rover::Suppression.plan(summary, **options(
        history: [{name: "bad", ranges: [{covers: [{line: "A", shift: "day"}], value: 4}]}]
      ))
    end
  end

  def test_bounds
    plan = Rover::Suppression.plan(summary, **options(bounds: [1, 100]))
    assert plan.feasible?
    rows = plan.audit_table.to_a
    assert rows.all? { |r| r["count"] >= 1 && r["count"] <= 100 }
  end

  def test_bounds_can_force_uniqueness
    plan = Rover::Suppression.plan(summary, **options(
      bounds: {{line: "A", shift: "day"} => [3, 3]}
    ))
    refute plan.feasible?
    assert_equal [], plan.blockers.first[:ranges]
    error = assert_raises(Rover::Suppression::Error) { plan.public_table }
    assert_includes error.message, "count bounds alone"
  end

  def test_no_protection_needed
    plan = Rover::Suppression.plan(summary, **options(protect: [], blankable: {}))
    assert plan.feasible?
    assert_equal [], plan.blanked
    assert_equal 0, plan.loss
    rows = plan.public_table.to_a
    details = rows.select { |r| r["line"] && r["shift"] }
    assert_equal [3, 17, 8, 22], details.map { |r| r["count"] }
  end

  def test_unknown_cell
    assert_raises(ArgumentError) do
      Rover::Suppression.plan(summary, **options(protect: [{line: "C", shift: "day"}]))
    end
  end
end
