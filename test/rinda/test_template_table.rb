# frozen_string_literal: false
require 'test/unit'
require 'rinda/tuplespace'
require 'rinda/template_table'

module Rinda

  class TemplateTableTest < Test::Unit::TestCase

    def shift(name, tuples, approved)
      { :name => name, :tuples => tuples, :approved => approved }
    end

    def test_prompt_day_shift_uses_first_and_third_candidates
      day = shift('day', [
        [:box, 'north', 10, 'A'],
        [:box, 'north', 20, 'B'],
        [:box, 'south', 10, 'C'],
        [:box, 'south', 20, 'D'],
      ], %w[A B C])

      candidates = [
        [:box, 'north', nil, nil],
        [:box, nil, 10, nil],
        [:box, 'south', 10, nil],
        [:box, 'north', 20, nil],
      ]

      plan = TemplateTable.plan(:shifts => [day], :candidates => candidates,
                                :costs => [1, 1, 3, 4])

      assert_true(plan.feasible?)
      assert_equal([1, 3], plan.candidate_numbers)
      assert_equal(4, plan.cost)
      assert_equal([[:box, 'north', nil, nil], [:box, 'south', 10, nil]],
                   plan.templates)
      assert_equal([[:box, 'north', 10, 'A'], [:box, 'north', 20, 'B']],
                   plan.batches_for('day')[0].tuples)
      assert_equal([[:box, 'south', 10, 'C']],
                   plan.batches_for('day')[1].tuples)
    end

    def test_prompt_shared_table_uses_second_and_fourth_candidates
      day = shift('day', [
        [:box, 'north', 10, 'A'],
        [:box, 'north', 20, 'B'],
        [:box, 'south', 10, 'C'],
        [:box, 'south', 20, 'D'],
      ], %w[A B C])
      night = shift('night', [
        [:box, 'north', 10, 'A'],
        [:box, 'north', 20, 'B'],
        [:box, 'north', 30, 'E'],
        [:box, 'south', 10, 'C'],
      ], %w[A B C])

      candidates = [
        [:box, 'north', nil, nil],
        [:box, nil, 10, nil],
        [:box, 'south', 10, nil],
        [:box, 'north', 20, nil],
      ]

      plan = TemplateTable.plan(:shifts => [day, night],
                                :candidates => candidates,
                                :costs => [1, 1, 3, 4])

      assert_true(plan.feasible?)
      assert_equal([2, 4], plan.candidate_numbers)
      assert_equal(5, plan.cost)
      assert_equal(%w[A C].sort, plan.occurrences_for('day')[0, 2].sort)
      assert_equal(%w[B], [plan.occurrences_for('day')[2]])
      assert_equal(%w[A B C].sort, plan.occurrences_for('night').sort)
    end

    def test_without_fourth_candidate_shared_table_is_impossible
      day = shift('day', [
        [:box, 'north', 10, 'A'],
        [:box, 'north', 20, 'B'],
        [:box, 'south', 10, 'C'],
        [:box, 'south', 20, 'D'],
      ], %w[A B C])
      night = shift('night', [
        [:box, 'north', 10, 'A'],
        [:box, 'north', 20, 'B'],
        [:box, 'north', 30, 'E'],
        [:box, 'south', 10, 'C'],
      ], %w[A B C])

      candidates = [
        [:box, 'north', nil, nil],
        [:box, nil, 10, nil],
        [:box, 'south', 10, nil],
      ]

      plan = TemplateTable.plan(:shifts => [day, night],
                                :candidates => candidates,
                                :costs => [1, 1, 3])

      assert_false(plan.feasible?)
      assert_equal([], plan.candidate_numbers)
      assert_nil(plan.cost)
      assert_equal([], plan.evidence[:missing])
      assert_true(plan.evidence[:duplicates].any? { |item|
        item[:shift] == 'day' && item[:occurrence] == 'A'
      })
      assert_true(plan.evidence[:duplicates].any? { |item|
        item[:shift] == 'day' && item[:occurrence] == 'C'
      })
      assert_true(plan.evidence[:out_of_scope].any? { |item|
        item[:shift] == 'night' && item[:occurrence] == 'E'
      })
    end

    def test_missing_occurrence_is_reported
      shift = shift('one', [[:box, 'north', 10, 'A']], %w[A Z])
      plan = TemplateTable.plan(:shifts => [shift],
                                :candidates => [[:box, 'north', nil, nil]],
                                :costs => [1])

      assert_false(plan.feasible?)
      assert_equal([{ :shift => 'one', :occurrence => 'Z',
                      :reason => :not_in_tuplespace }],
                   plan.evidence[:missing])
    end

    def test_same_content_with_distinct_occurrences_is_accounted_twice
      tuples = [
        [:box, 'north', 10, 'A1'],
        [:box, 'north', 10, 'A2'],
      ]
      approved = %w[A1 A2]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, approved)],
        :candidates => [[:box, 'north', 10, nil]],
        :costs => [1]
      )

      assert_true(plan.feasible?)
      assert_equal([1], plan.candidate_numbers)
      assert_equal(2, plan.batches_for('one')[0].tuples.size)
      assert_equal(%w[A1 A2], plan.occurrences_for('one').sort)
    end

    def test_same_content_with_one_approved_occurrence_is_out_of_scope
      tuples = [
        [:box, 'north', 10, 'A1'],
        [:box, 'north', 10, 'A2'],
      ]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A1])],
        :candidates => [[:box, 'north', 10, nil]],
        :costs => [1]
      )

      assert_false(plan.feasible?)
      assert_true(plan.evidence[:out_of_scope].any? { |item|
        item[:occurrence] == 'A2'
      })
    end

    def test_duplicate_occurrence_within_one_read_all_result_is_rejected
      ts = Rinda::TupleSpace.new
      ts.write([:box, 'north', 10, 'A'])
      ts.write([:box, 'north', 10, 'A'])
      plan = TemplateTable.plan(
        :shifts => [{ :name => 'one', :tuplespace => ts,
                      :approved => %w[A] }],
        :candidates => [[:box, 'north', 10, nil]],
        :costs => [1],
        :occurrence => 3
      )

      assert_false(plan.feasible?)
      assert_true(plan.evidence[:duplicates].any? { |item|
        item[:occurrence] == 'A' && item[:within_candidate] == [[1, 2]]
      })
    end

    def test_ties_use_lexicographically_smallest_candidate_numbers
      tuples = [[:box, 'north', 10, 'A']]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A])],
        :candidates => [
          [:box, nil, 10, nil],
          [:box, 'north', nil, nil],
        ],
        :costs => [1, 1]
      )

      assert_true(plan.feasible?)
      assert_equal([1], plan.candidate_numbers)
    end

    def test_empty_template_is_allowed_for_a_shift
      day = shift('day', [[:box, 'north', 10, 'A']], %w[A])
      night = shift('night', [[:box, 'south', 10, 'B']], %w[B])
      plan = TemplateTable.plan(
        :shifts => [day, night],
        :candidates => [
          [:box, 'north', nil, nil],
          [:box, 'south', nil, nil],
        ],
        :costs => [1, 1]
      )

      assert_true(plan.feasible?)
      assert_equal([1, 2], plan.candidate_numbers)
      assert_equal([], plan.batches_for('day')[1].tuples)
      assert_equal([], plan.batches_for('night')[0].tuples)
    end

    def test_array_template_with_extra_column_never_matches
      ts = Rinda::TupleSpace.new
      ts.write([:box, 'north', 10, 'A', 'extra'])
      plan = TemplateTable.plan(
        :shifts => [{ :name => 'one', :tuplespace => ts,
                      :approved => %w[A] }],
        :candidates => [[:box, 'north', 10, nil]],
        :costs => [1],
        :occurrence => 3
      )

      assert_false(plan.feasible?)
      assert_equal([:uncovered], plan.evidence[:missing].map { |m| m[:reason] })
    end

    def test_nil_field_in_a_real_tuple_matches_a_nil_template_position
      ts = Rinda::TupleSpace.new
      ts.write([:box, 'north', nil, 'A'])
      plan = TemplateTable.plan(
        :shifts => [{ :name => 'one', :tuplespace => ts,
                      :approved => %w[A] }],
        :candidates => [[:box, 'north', nil, nil], [:box, 'north', 10, nil]],
        :costs => [1, 1],
        :occurrence => 3
      )

      assert_true(plan.feasible?)
      assert_equal([1], plan.candidate_numbers)
      assert_equal([[:box, 'north', nil, 'A']], plan.batches_for('one')[0].tuples)
    end

    def test_hash_tuples_with_string_keys_and_nil_field
      tuples = [
        { 'kind' => 'box', 'library' => 'north', 'slot' => 30, 'occurrence' => 'A' },
        { 'kind' => 'box', 'library' => 'north', 'slot' => 20, 'occurrence' => 'B' },
        { 'kind' => 'box', 'library' => 'south', 'slot' => 10, 'occurrence' => 'C' },
      ]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A B C])],
        :candidates => [
          { 'kind' => 'box', 'library' => 'north', 'slot' => nil, 'occurrence' => nil },
          { 'kind' => 'box', 'library' => nil, 'slot' => 10, 'occurrence' => nil },
        ],
        :costs => [1, 1]
      )

      assert_true(plan.feasible?)
      assert_equal([1, 2], plan.candidate_numbers)
      assert_equal(%w[A B C], plan.occurrences_for('one').sort)
      assert_equal(1, plan.batches_for('one')[1].tuples.size)
    end

    def test_hash_tuple_can_use_a_configured_occurrence_field
      tuples = [
        { 'kind' => 'box', 'slot' => 10, 'seq' => 'A' },
      ]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A])],
        :candidates => [{ 'kind' => 'box', 'slot' => 10, 'seq' => nil }],
        :costs => [1],
        :occurrence => 'seq'
      )

      assert_true(plan.feasible?)
      assert_equal([1], plan.candidate_numbers)
    end

    def test_simple_ruby_type_patterns_work_as_native_templates
      tuples = [
        [:box, 'north', 10, 'A'],
        [:box, 'north', '10', 'B'],
      ]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A B])],
        :candidates => [
          [:box, 'north', String, nil],
          [:box, 'north', Integer, nil],
        ],
        :costs => [1, 1]
      )

      assert_true(plan.feasible?)
      assert_equal([1, 2], plan.candidate_numbers)
      assert_equal([[:box, 'north', '10', 'B']], plan.batches_for('one')[0].tuples)
      assert_equal([[:box, 'north', 10, 'A']], plan.batches_for('one')[1].tuples)
    end

    def test_regular_expression_and_range_are_native_template_values
      tuples = [
        [:box, 'north', 10, 'A'],
        [:box, 'north', 20, 'B'],
      ]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A B])],
        :candidates => [
          [:box, /^nor/, 10..20, nil],
        ],
        :costs => [1]
      )

      assert_true(plan.feasible?)
      assert_equal(2, plan.batches_for('one')[0].tuples.size)
    end

    def test_occurrence_field_is_not_used_to_construct_templates
      tuples = [[:box, 'north', 10, 'A']]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A])],
        :candidates => [[:box, 'north', nil, nil]],
        :costs => [1]
      )
      assert_equal([[:box, 'north', nil, nil]], plan.templates)
    end

    def test_archive_payload_keeps_every_selected_batch
      day = shift('day', [[:box, 'north', 10, 'A']], %w[A])
      night = shift('night', [[:box, 'south', 10, 'B']], %w[B])
      plan = TemplateTable.plan(
        :shifts => [day, night],
        :candidates => [[:box, 'north', nil, nil], [:box, 'south', nil, nil]],
        :costs => [1, 1]
      )

      assert_true(plan.feasible?)
      assert_equal([1, 2], plan.candidate_numbers)
      payload = plan.archive_for('day')
      assert_equal(2, payload.size)
      assert_equal([[:box, 'north', 10, 'A']], payload[0][:tuples])
      assert_equal([], payload[1][:tuples])
      assert_equal([:box, 'south', nil, nil], payload[1][:template])
      assert_equal([[:box, 'south', 10, 'B']], plan.archive_for('night')[1][:tuples])
    end

    def test_plan_reports_full_read_results_per_shift
      tuples = [[:box, 'north', 10, 'A'], [:box, 'north', 20, 'B']]
      plan = TemplateTable.plan(
        :shifts => [shift('one', tuples, %w[A B])],
        :candidates => [[:box, 'north', nil, nil]],
        :costs => [1]
      )

      assert_equal([[:box, 'north', 10, 'A'], [:box, 'north', 20, 'B']],
                   plan.read_result('one', 1))
      assert_equal({ 1 => [[:box, 'north', 10, 'A'], [:box, 'north', 20, 'B']] },
                   plan.results_for(1))
    end

    def test_shifts_can_be_named_with_a_hash
      day = { :tuples => [[:box, 'north', 10, 'A']], :approved => %w[A] }
      plan = TemplateTable.plan(
        :shifts => { 'day' => day },
        :candidates => [[:box, 'north', nil, nil]],
        :costs => [1]
      )

      assert_true(plan.feasible?)
      assert_equal(['day'], plan.batches.keys)
      assert_equal([[:box, 'north', 10, 'A']], plan.batches['day'][0].tuples)
    end

    def test_unknown_occurrence_is_uncovered_when_not_in_frozen_tuples
      plan = TemplateTable.plan(
        :shifts => [shift('one', [[:box, 'north', 10, 'A']], %w[A Z])],
        :candidates => [[:box, 'north', nil, nil]],
        :costs => [1]
      )
      assert_false(plan.feasible?)
      assert_equal([:not_in_tuplespace], plan.evidence[:missing].map { |m| m[:reason] })
    end

    def test_occurrence_covered_nowhere_is_uncovered
      plan = TemplateTable.plan(
        :shifts => [shift('one', [[:box, 'north', 10, 'A'], [:box, 'south', 20, 'Z']], %w[A Z])],
        :candidates => [[:box, 'north', nil, nil]],
        :costs => [1]
      )
      assert_false(plan.feasible?)
      assert_equal([:uncovered], plan.evidence[:missing].map { |m| m[:reason] })
    end

    def test_normal_read_take_and_notify_keep_working_on_the_same_space
      ts = Rinda::TupleSpace.new
      entry = ts.write([:box, 'north', 10, 'A'])
      assert_equal([[:box, 'north', 10, 'A']], ts.read_all([:box, 'north', nil, nil]))
      assert_equal([:box, 'north', 10, 'A'], ts.read([:box, 'north', 10, nil], 0))
      assert_equal([:box, 'north', 10, 'A'], ts.take([:box, 'north', 10, nil], 0))
      assert_equal([], ts.read_all([:box, nil, nil, nil]))

      notifier = ts.notify('write', [:box, nil, nil, nil])
      ts.write([:box, 'north', 20, 'B'])
      assert_equal(['write', [:box, 'north', 20, 'B']], notifier.pop)
      notifier.cancel
      entry.cancel
    end

    def test_planning_does_not_consume_tuples
      ts = Rinda::TupleSpace.new
      ts.write([:box, 'north', 10, 'A'])
      plan = TemplateTable.plan(
        :shifts => [{ :name => 'one', :tuplespace => ts,
                      :approved => %w[A] }],
        :candidates => [[:box, 'north', nil, nil]],
        :costs => [1],
        :occurrence => 3
      )

      assert_true(plan.feasible?)
      assert_equal([[:box, 'north', 10, 'A']], ts.read_all([:box, nil, nil, nil]))
    end

    def test_candidate_hashes_and_template_entries
      ts = Rinda::TupleSpace.new
      ts.write([:box, 'north', 10, 'A'])
      entry = Rinda::TemplateEntry.new([:box, 'north', nil, nil])
      plan = TemplateTable.plan(
        :shifts => [{ :name => 'one', :tuplespace => ts,
                      :approved => %w[A] }],
        :candidates => [
          { :template => [:box, 'south', nil, nil], :cost => 5 },
          entry,
        ],
        :occurrence => 3
      )

      assert_true(plan.feasible?)
      assert_equal([2], plan.candidate_numbers)
      assert_equal(1, plan.cost)
    end
  end
end
