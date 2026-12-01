# frozen_string_literal: true
require 'test_helper'

class JSONProjectionTest < Test::Unit::TestCase
  class Detail
    attr_reader :code

    def initialize(code)
      @code = code
    end
  end

  def as_json_callback(calls = nil)
    ->(object, is_key) do
      calls << object if calls
      {"code" => object.code, "related" => [object]}
    end
  end

  def test_shared_object_at_multiple_paths
    shared = {"code" => "A17", "boxes" => 2}
    output = StringIO.new
    receipts = JSON::Projection.write_each(
      [{"summary" => shared, "detail" => shared}],
      paths: %w[summary.code detail.code detail.boxes],
      to: output,
    )

    assert_equal 1, receipts.size
    assert_predicate receipts[0], :accepted?
    assert_equal 0, receipts[0].index
    assert_equal %({"summary":{"code":"A17"},"detail":{"code":"A17","boxes":2}}) + "\n",
                 output.string
  end

  def test_cycle_after_conversion_is_rejected
    detail = Detail.new("B02")
    calls = []
    output = StringIO.new
    receipts = JSON::Projection.write_each(
      [{"detail" => detail}],
      paths: %w[detail],
      to: output,
      as_json: as_json_callback(calls),
    )

    assert_equal 1, receipts.size
    receipt = receipts[0]
    assert_predicate receipt, :rejected?
    assert_equal :circular_reference, receipt.reason
    assert_equal "$.detail", receipt.expansion_path
    assert_equal "$.detail.related[0]", receipt.cycle_path
    assert_equal "", output.string
    # The callback ran once for $.detail, but not again for the back edge.
    assert_equal [detail], calls
  end

  def test_same_object_succeeds_in_later_record_with_narrower_rule
    detail = Detail.new("B02")
    output = StringIO.new
    rules = [%w[detail], %w[detail.code]]
    receipts = JSON::Projection.write_each(
      [{"detail" => detail}, {"detail" => detail}],
      paths: ->(_record, index) { rules[index] },
      to: output,
      as_json: as_json_callback,
    )

    assert_equal [false, true], receipts.map(&:accepted?)
    assert_equal [0, 1], receipts.map(&:index)
    assert_equal %({"detail":{"code":"B02"}}) + "\n", output.string
  end

  def test_batch_writes_only_accepted_records_in_order
    shared = {"code" => "A17", "boxes" => 2}
    detail = Detail.new("B02")
    records = [
      {"summary" => shared, "detail" => shared},
      {"detail" => detail},
      {"detail" => detail},
    ]
    rules = [
      %w[summary.code detail.code detail.boxes],
      %w[detail],
      %w[detail.code],
    ]
    output = StringIO.new
    receipts = JSON::Projection.write_each(
      records,
      paths: ->(_record, index) { rules[index] },
      to: output,
      as_json: as_json_callback,
    )

    assert_equal 3, receipts.size
    assert_equal [true, false, true], receipts.map(&:accepted?)
    assert_equal [0, 1, 2], receipts.map(&:index)
    assert_equal "$.detail", receipts[1].expansion_path
    assert_equal "$.detail.related[0]", receipts[1].cycle_path
    assert_equal <<~LINES, output.string
      {"summary":{"code":"A17"},"detail":{"code":"A17","boxes":2}}
      {"detail":{"code":"B02"}}
    LINES
  end

  def test_removing_circular_field_allows_export
    detail = Detail.new("B02")
    record = {"detail" => detail}

    rejected_output = StringIO.new
    rejected = JSON::Projection.write_each(
      [record],
      paths: %w[detail.code detail.related],
      to: rejected_output,
      as_json: as_json_callback,
    )
    assert_predicate rejected[0], :rejected?
    assert_equal "$.detail.related[0]", rejected[0].cycle_path
    assert_equal "", rejected_output.string

    accepted_output = StringIO.new
    accepted = JSON::Projection.write_each(
      [record],
      paths: %w[detail.code],
      to: accepted_output,
      as_json: as_json_callback,
    )
    assert_predicate accepted[0], :accepted?
    assert_equal %({"detail":{"code":"B02"}}) + "\n", accepted_output.string
  end

  def test_single_arity_as_json_callback
    detail = Detail.new("B02")
    output = StringIO.new
    receipts = JSON::Projection.write_each(
      [{"detail" => detail}],
      paths: %w[detail.code],
      to: output,
      as_json: ->(object) { {"code" => object.code} },
    )

    assert_predicate receipts[0], :accepted?
    assert_equal %({"detail":{"code":"B02"}}) + "\n", output.string
  end

  def test_rules_given_as_block
    output = StringIO.new
    receipts = JSON::Projection.write_each(
      [{"keep" => 1, "drop" => 2}, {"keep" => 3, "drop" => 4}],
      to: output,
    ) { |_record, _index| %w[keep] }

    assert_equal [true, true], receipts.map(&:accepted?)
    assert_equal "{\"keep\":1}\n{\"keep\":3}\n", output.string
  end

  def test_unselected_values_are_not_visited
    exploded = false
    output = StringIO.new
    receipts = JSON::Projection.write_each(
      [{"keep" => 1, "secret" => Detail.new("B02")}],
      paths: %w[keep],
      to: output,
      as_json: ->(_object) { exploded = true },
    )

    assert_predicate receipts[0], :accepted?
    assert_equal false, exploded
    assert_equal "{\"keep\":1}\n", output.string
  end

  def test_generate_behavior_is_unchanged
    assert_equal '{"a":[1,2]}', JSON.generate({"a" => [1, 2]})
  end
end
