require "minitest/autorun"
require_relative "../../lib/pgsync"

module PgSync
  module LabelSequence
    class PlannerTest < Minitest::Test
      # small library cap from the handoff brief
      MAX = 12

      def state(key, increment:, last_value:, is_called:)
        SequenceState.new(
          key: key,
          increment: increment,
          last_value: last_value,
          is_called: is_called,
          cache_size: 1,
          cycle: false,
          min_value: 1,
          max_value: MAX
        )
      end

      def seq_a
        # step 2, original next value 2
        state("public.seq_a", increment: 2, last_value: 2, is_called: false)
      end

      def seq_b
        # step 3, last_value 3 and never drawn, so original next is 3
        state("public.seq_b", increment: 3, last_value: 3, is_called: false)
      end

      def test_a_alone_skips_retained_four
        plan = Planner.new(
          states: {"public.seq_a" => seq_a},
          demands: {"public.seq_a" => 2},
          occupancy: {"public.seq_a" => [NumberRange.new(4, 4)]},
          order: ["public.seq_a"]
        ).plan

        assert_equal [6, 8], plan.assignments.first.numbers
      end

      def test_b_alone_uses_three_and_six
        plan = Planner.new(
          states: {"public.seq_b" => seq_b},
          demands: {"public.seq_b" => 2},
          occupancy: {"public.seq_b" => []},
          order: ["public.seq_b"]
        ).plan

        assert_equal [3, 6], plan.assignments.first.numbers
      end

      def test_both_sequences_share_one_label_domain
        # the COPY brings in 9, which sits on B's phase (3, 6, 9, 12)
        plan = Planner.new(
          states: {"public.seq_a" => seq_a, "public.seq_b" => seq_b},
          demands: {"public.seq_a" => 2, "public.seq_b" => 2},
          occupancy: {
            "public.seq_a" => [NumberRange.new(4, 4)],
            "public.seq_b" => [NumberRange.new(9, 9)]
          },
          order: ["public.seq_a", "public.seq_b"]
        ).plan

        by_key = plan.assignments.to_h { |assignment| [assignment.key, assignment] }
        assert_equal [8, 10], by_key["public.seq_a"].numbers
        assert_equal [3, 6], by_key["public.seq_b"].numbers
        assert_equal 10, plan.max_high
      end

      def test_claims_split_across_tables_keep_one_contiguous_window
        plan = Planner.new(
          states: {"public.seq_a" => seq_a, "public.seq_b" => seq_b},
          demands: {"public.seq_a" => 2, "public.seq_b" => 2},
          occupancy: {
            "public.seq_a" => [NumberRange.new(4, 4)],
            "public.seq_b" => [NumberRange.new(9, 9)]
          },
          order: ["public.seq_a", "public.seq_b"],
          claims: {
            "public.seq_a" => [{table: "public.orders", count: 1}, {table: "public.invoices", count: 1}],
            "public.seq_b" => [{table: "public.receipts", count: 2}]
          }
        ).plan

        assignment = plan.assignments.first
        assert_equal [8, 10], assignment.numbers
        assert_equal [{table: "public.orders", count: 1}, {table: "public.invoices", count: 1}], assignment.claims
      end

      def test_reserved_eight_to_ten_makes_the_sheet_unsignable
        error = assert_raises(LabelSequence::Error) do
          Planner.new(
            states: {"public.seq_a" => seq_a, "public.seq_b" => seq_b},
            demands: {"public.seq_a" => 2, "public.seq_b" => 2},
            occupancy: {
              "public.seq_a" => [NumberRange.new(4, 4), NumberRange.new(8, 10)],
              "public.seq_b" => [NumberRange.new(9, 9)]
            },
            order: ["public.seq_a", "public.seq_b"]
          ).plan
        end
        assert_match "No feasible label handoff", error.message
      end

      def test_windows_never_intersect_and_keep_phase
        states = {
          "public.s1" => state("public.s1", increment: 2, last_value: 1, is_called: false),
          "public.s2" => state("public.s2", increment: 3, last_value: 1, is_called: false),
          "public.s3" => state("public.s3", increment: 5, last_value: 1, is_called: false)
        }
        states.each_value { |sequence_state| sequence_state.instance_variable_set(:@max_value, 20) }
        plan = Planner.new(
          states: states,
          demands: {"public.s1" => 3, "public.s2" => 3, "public.s3" => 3},
          occupancy: states.keys.each_with_object({}) { |key, acc| acc[key] = [] },
          order: ["public.s1", "public.s2", "public.s3"]
        ).plan

        issued = plan.assignments.flat_map(&:numbers)
        assert_equal issued.size, issued.uniq.size

        plan.assignments.each do |assignment|
          sequence_state = states[assignment.key]
          assignment.numbers.each do |number|
            assert_equal 0, (number - sequence_state.original_next) % sequence_state.increment
            assert number >= sequence_state.original_next
            assert number <= sequence_state.max_value
          end
        end
      end

      def test_min_max_then_order_tie_break
        states = {
          "public.s1" => state("public.s1", increment: 1, last_value: 1, is_called: false),
          "public.s2" => state("public.s2", increment: 1, last_value: 1, is_called: false)
        }
        plan = Planner.new(
          states: states,
          demands: {"public.s1" => 2, "public.s2" => 2},
          occupancy: {"public.s1" => [], "public.s2" => []},
          order: ["public.s1", "public.s2"]
        ).plan

        assert_equal [[1, 2], [3, 4]], plan.assignments.map(&:numbers)
      end

      def test_rejections_explain_which_occupancy_blocked_the_early_start
        plan = Planner.new(
          states: {"public.seq_a" => seq_a},
          demands: {"public.seq_a" => 2},
          occupancy: {"public.seq_a" => [NumberRange.new(4, 4)]},
          order: ["public.seq_a"]
        ).plan

        rejection = plan.rejections.find { |item| item.rejected_start == 2 }
        assert rejection
        assert_match "4..4", rejection.reason
      end

      def test_billion_number_reservation_and_huge_guarantee_are_not_enumerated
        huge = 5_000_000_000
        giant = state("public.big", increment: 1, last_value: 1, is_called: false)
        giant.instance_variable_set(:@max_value, huge * 2)

        started = Time.now
        plan = Planner.new(
          states: {"public.big" => giant},
          demands: {"public.big" => 1_000_000},
          occupancy: {"public.big" => [NumberRange.new(1, huge)]},
          order: ["public.big"]
        ).plan
        elapsed = Time.now - started

        assert_equal huge + 1, plan.assignments.first.start
        assert_equal huge + 1_000_000, plan.assignments.first.high
        assert elapsed < 2, "planner enumerated values instead of jumping ranges"
      end

      def test_non_coprime_increments_detect_shared_lattice_collision
        states = {
          "public.even" => state("public.even", increment: 2, last_value: 0, is_called: true),
          "public.mult4" => state("public.mult4", increment: 4, last_value: 0, is_called: true)
        }
        # original next values are 2 and 4; a two-value window of mult4 at 4,8
        # collides with even's phase at 4 and 8
        plan = Planner.new(
          states: states,
          demands: {"public.even" => 2, "public.mult4" => 2},
          occupancy: {"public.even" => [], "public.mult4" => []},
          order: ["public.even", "public.mult4"]
        ).plan

        issued = plan.assignments.flat_map(&:numbers)
        assert_equal issued.size, issued.uniq.size
      end

      def test_validation_rejects_cached_cyclic_and_non_positive_increment
        cached = SequenceState.new(key: "x", increment: 1, last_value: 1, is_called: false,
                                   cache_size: 20, cycle: false, min_value: 1, max_value: 10)
        assert_raises(LabelSequence::Error) { cached.validate! }

        cyclic = SequenceState.new(key: "x", increment: 1, last_value: 1, is_called: false,
                                   cache_size: 1, cycle: true, min_value: 1, max_value: 10)
        assert_raises(LabelSequence::Error) { cyclic.validate! }

        backwards = SequenceState.new(key: "x", increment: -1, last_value: 1, is_called: false,
                                      cache_size: 1, cycle: false, min_value: 1, max_value: 10)
        assert_raises(LabelSequence::Error) { backwards.validate! }
      end

      def test_original_next_uses_last_value_and_is_called
        called = state("public.c", increment: 3, last_value: 9, is_called: true)
        assert_equal 12, called.original_next

        untouched = state("public.u", increment: 3, last_value: 3, is_called: false)
        assert_equal 3, untouched.original_next
      end

      def test_range_starting_below_original_next_is_clamped_not_dropped
        # original next is 2; a range 1..4 must still block the on-phase value 4
        plan = Planner.new(
          states: {"public.seq_a" => seq_a},
          demands: {"public.seq_a" => 2},
          occupancy: {"public.seq_a" => [NumberRange.new(1, 4)]},
          order: ["public.seq_a"]
        ).plan

        assert_equal [6, 8], plan.assignments.first.numbers
      end
    end
  end
end
