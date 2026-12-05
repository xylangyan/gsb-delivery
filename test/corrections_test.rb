require "minitest/autorun"
require_relative "../lib/rover"

class CorrectionsTest < Minitest::Test
  include Rover::Corrections
  def fixture
    l = SourceTable.new(name: "L", data: {k: [1, 1], note: ["旧一", "旧二"]})
    r = SourceTable.new(name: "R", data: {k: [1, 1], note: [nil, "新"]})
    {l: l, r: r}
  end

  def main_view(l, r)
    View.new(name: "main", left: l, right: r, on: :k)
  end

  def test_matches_rover_fallback
    l = SourceTable.new(name: "L", data: {k: [1, 2], note: ["旧一", "旧二"]})
    r = SourceTable.new(name: "R", data: {k: [1, 2], note: [nil, "新"]})
    view = main_view(l, r)
    expected = Rover::DataFrame.new(l.to_h).left_join(Rover::DataFrame.new(r.to_h), on: [:k])
    actual = [view.read(0, 0, "note").value, view.read(1, 1, "note").value]
    assert_equal expected["note"].to_a, actual
  end

  def test_false_from_right_falls_back_like_ordinary_join
    l = SourceTable.new(name: "L", data: {k: [1, 1], flag: [true, true]})
    r = SourceTable.new(name: "R", data: {k: [1, 1], flag: [false, true]})
    view = main_view(l, r)
    cell = view.read(0, 0, "flag")
    assert_equal true, cell.value
    assert_equal "L", cell.source
  end

  def test_single_view_chooses_cheapest_original_cell
    l, r = fixture.values_at(:l, :r)
    view = main_view(l, r)
    request = Request.new(view: "main", left_row: 0, right_row: 0, column: "note", value: "新")
    allowances = [
      Allowance.new(source: "L", column: "note", rows: IntervalSet.all(2), value: "新", cost: 1),
      Allowance.new(source: "R", column: "note", rows: IntervalSet.single(0), value: "新", cost: 2)
    ]
    result = Planner.new(views: [view], sources: [l, r], requests: [request], allowances: allowances).solve
    assert result.applied?
    assert_equal 1, result.total_cost
    assert_equal [["L", 0, "note"]], result.edits.map { |e| [e.source, e.row, e.column] }
  end

  def test_registered_origin_beats_cheaper_cell
    l, r = fixture.values_at(:l, :r)
    view = main_view(l, r)
    request = Request.new(view: "main", left_row: 0, right_row: 0, column: "note", value: "新",
                          origins: [OriginalCell.new(source: "R", row: 0, column: "note")])
    allowances = [
      Allowance.new(source: "L", column: "note", rows: IntervalSet.all(2), value: "新", cost: 1),
      Allowance.new(source: "R", column: "note", rows: IntervalSet.single(0), value: "新", cost: 2)
    ]
    result = Planner.new(views: [view], sources: [l, r], requests: [request], allowances: allowances).solve
    assert result.applied?
    assert_equal 2, result.total_cost
    assert_equal [["R", 0, "note"]], result.edits.map { |e| [e.source, e.row, e.column] }
  end

  def test_two_views_with_shared_original_table_have_no_common_edit
    l, r = fixture.values_at(:l, :r)
    s = SourceTable.new(name: "S", data: {k: [1], note: ["旧一"]})
    main = main_view(l, r)
    second = View.new(name: "second", left: s, right: l, on: :k)
    signature = SignedCell.new(view: "second", column: "note", value: "旧一",
                               scope: Block.from(left: IntervalSet.single(0), right: IntervalSet.single(0)),
                               origin_source: "L", origin_rows: IntervalSet.single(0))
    request = Request.new(view: "main", left_row: 0, right_row: 0, column: "note", value: "新")
    allowances = [
      Allowance.new(source: "L", column: "note", rows: IntervalSet.all(2), value: "新", cost: 1),
      Allowance.new(source: "R", column: "note", rows: IntervalSet.single(0), value: "新", cost: 2)
    ]
    result = Planner.new(views: [main, second], sources: [l, r, s], requests: [request],
                         signatures: [signature], allowances: allowances).solve
    refute result.applied?
    kinds = result.blockers.map { |b| b[:kind] }
    assert_includes kinds, :signed_origin
    assert_includes kinds, :unrequested_change
  end

  def test_two_views_second_cell_explicitly_allowed
    l, r = fixture.values_at(:l, :r)
    s = SourceTable.new(name: "S", data: {k: [1], note: ["旧一"]})
    main = main_view(l, r)
    second = View.new(name: "second", left: s, right: l, on: :k)
    signature = SignedCell.new(view: "second", column: "note", value: "旧一",
                               scope: Block.from(left: IntervalSet.single(0), right: IntervalSet.single(0)),
                               origin_source: "L", origin_rows: IntervalSet.single(0))
    requests = [
      Request.new(view: "main", left_row: 0, right_row: 0, column: "note", value: "新",
                  origins: [OriginalCell.new(source: "R", row: 0, column: "note")]),
      Request.new(view: "main", left_row: 1, right_row: 0, column: "note", value: "新",
                  origins: [OriginalCell.new(source: "R", row: 0, column: "note")])
    ]
    allowances = [Allowance.new(source: "R", column: "note", rows: IntervalSet.single(0), value: "新", cost: 2)]
    result = Planner.new(views: [main, second], sources: [l, r, s], requests: requests,
                         signatures: [signature], allowances: allowances).solve
    assert result.applied?
    assert_equal ["R", 0], [result.edits.first.source, result.edits.first.row]
    assert_equal "新", result.dispositions.first.after.value
    assert_equal "R", result.dispositions.first.after.source
  end

  def test_signed_origin_value_cannot_be_coincidentally_replaced
    l = SourceTable.new(name: "L", data: {k: [1], note: ["旧一"]})
    r = SourceTable.new(name: "R", data: {k: [1], note: ["旧一"]})
    view = main_view(l, r)
    signature = SignedOrigin.new(source: "L", column: "note", rows: IntervalSet.single(0))
    request = Request.new(view: "main", left_row: 0, right_row: 0, column: "note", value: "旧一")
    allowances = [Allowance.new(source: "L", column: "note", rows: IntervalSet.single(0), value: "旧一", cost: 0)]
    result = Planner.new(views: [view], sources: [l, r], requests: [request],
                         signatures: [signature], allowances: allowances).solve
    refute result.applied?
  end

  def test_signature_requires_original_origin_not_coincidental_equal_value
    l = SourceTable.new(name: "L", data: {k: [1, 1], note: ["旧一", "旧二"]})
    r = SourceTable.new(name: "R", data: {k: [1, 1], note: [nil, "新"]})
    view = main_view(l, r)

    # The pair (L0, R0) is signed to R1's value 新, not to an equal value
    # that L0 could take.
    signature = SignedCell.new(
      view: "main", column: "note", value: "新",
      scope: Block.from(left: IntervalSet.single(0), right: IntervalSet.single(0)),
      origin_source: "R", origin_rows: IntervalSet.single(1)
    )
    # Change L0 to 新: the pair (L0, R0) would then say 新 but from L0.
    edit = Edit.new(source: "L", row: 0, column: "note", old_value: "旧一", new_value: "新", cost: 1)
    verifier = Verifier.new(views: [view], sources: [l, r], requests: [], signatures: [signature])
    violations = verifier.verify([edit])
    refute_empty violations
    assert_includes violations.map(&:kind), :signed_origin_coverage
  end

  def test_large_repeated_key_stays_interval_blocks
    n = 20_000
    l = SourceTable.new(name: "L", data: {k: Array.new(n, 1), note: Array.new(n) { "旧一" }})
    r = SourceTable.new(name: "R", data: {k: Array.new(n, 1), note: Array.new(n) { |i| i.zero? ? nil : "旧一" }})
    view = main_view(l, r)
    assert_equal "旧一", view.read(0, 0, "note").value
    blocks = view.delivery_blocks("note")
    assert_equal ["旧一"], blocks.keys
    assert_operator blocks["旧一"].rects.size, :<=, 4
  end

  def test_joined_sample_matches_rover_output
    l = SourceTable.new(name: "L", data: {k: [1, 1], note: ["旧一", "旧二"]})
    r = SourceTable.new(name: "R", data: {k: [1, 1], note: [nil, "新"]})
    view = main_view(l, r)
    pairs = [[0, 0], [0, 1], [1, 0], [1, 1]]
    actual = pairs.map { |lr, rr| [lr, rr, view.read(lr, rr, "note").value] }
    rover = Rover::DataFrame.new({k: [1, 1], l: ["旧一", "旧二"]})
                          .left_join(Rover::DataFrame.new({k: [1, 1], r: [nil, "新"]}))
    assert_equal 4, rover.count
    assert_equal "旧一", actual[0][2]
    assert_equal "新", actual[1][2]
  end
end
