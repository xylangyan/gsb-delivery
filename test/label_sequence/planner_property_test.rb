require "minitest/autorun"
require_relative "../../lib/pgsync"

module PgSync
  module LabelSequence
    # exhaustive reference implementation for tiny instances, used to validate
    # the arithmetic planner against brute force
    class PlannerPropertyTest < Minitest::Test
      def test_planner_matches_brute_force_on_random_instances
        rng = Random.new(20261205)

        60.times do
          size = rng.rand(1..3)
          keys = size.times.map { |i| "public.s#{i}" }
          max_value = rng.rand(14..30)
          increments = keys.map { rng.rand(1..5) }
          demands = keys.each_with_object({}) { |key, acc| acc[key] = rng.rand(1..3) }

          states = keys.each_with_index.each_with_object({}) do |(key, index), acc|
            is_called = rng.rand(2).zero?
            last_value = is_called ? rng.rand(0..3) : rng.rand(1..4)
            acc[key] = SequenceState.new(
              key: key,
              increment: increments[index],
              last_value: last_value,
              is_called: is_called,
              cache_size: 1,
              cycle: false,
              min_value: 1,
              max_value: max_value
            )
          end

          occupancy = keys.each_with_object({}) do |key, acc|
            state = states[key]
            count = rng.rand(0..3)
            acc[key] = count.times.map do
              point = state.original_next + rng.rand(0..6) * state.increment
              NumberRange.new(point, point)
            end.uniq(&:lo)
          end

          expected = brute_force(states, demands, occupancy, keys)
          begin
            plan = Planner.new(
              states: states,
              demands: demands,
              occupancy: occupancy,
              order: keys
            ).plan
          rescue LabelSequence::Error
            assert_nil expected, "planner said infeasible but brute force found a solution"
            next
          end

          refute_nil expected, "planner found a solution but brute force found none"
          assert_equal expected[:max_high], plan.max_high,
            "suboptimal. instance=#{debug_instance(states, demands, occupancy, keys, plan, expected)}"
          assert_equal expected[:starts], plan.starts
          assert_windows_valid(plan, states, occupancy, demands, keys)
        end
      end

      def debug_instance(states, demands, occupancy, keys, plan, expected)
        {
          keys: keys,
          states: keys.map { |key| [key, states[key].increment, states[key].last_value, states[key].is_called, states[key].max_value] },
          demands: demands,
          occupancy: occupancy.transform_values { |ranges| ranges.map(&:to_a) },
          plan: plan.assignments.map { |assignment| [assignment.key, assignment.numbers] },
          expected: expected
        }.inspect
      end

      private

      def brute_force(states, demands, occupancy, keys)
        per_sequence = keys.map do |key|
          state = states[key]
          max_k = (state.max_value - state.original_next) / state.increment - (demands[key] - 1)
          feasible = (0..max_k).select do |k|
            window = demands[key].times.map { |i| state.original_next + (k + i) * state.increment }
            window.none? { |number| occupancy[key].any? { |range| range.contains?(number) } }
          end
          [key, feasible]
        end.to_h

        best = nil
        combinations(per_sequence, keys).each do |selection|
          windows = keys.map do |key|
            k = selection[key]
            state = states[key]
            demands[key].times.map { |i| state.original_next + (k + i) * state.increment }
          end
          next if windows.combination(2).any? { |a, b| !(a & b).empty? }

          starts = keys.map { |key| states[key].original_next + selection[key] * states[key].increment }
          max_high = windows.flatten.max
          candidate = {max_high: max_high, starts: starts}
          better = best.nil? || ([max_high, starts] <=> [best[:max_high], best[:starts]]) == -1
          best = candidate if better
        end
        best
      end

      def combinations(per_sequence, keys)
        return [{}] if keys.empty?

        head, *rest = keys
        combinations(per_sequence, rest).flat_map do |partial|
          per_sequence[head].map { |k| partial.merge(head => k) }
        end
      end

      def assert_windows_valid(plan, states, occupancy, demands, keys)
        plan.assignments.each do |assignment|
          state = states[assignment.key]
          assert_equal demands[assignment.key], assignment.count
          assignment.numbers.each_cons(2) do |a, b|
            assert_equal state.increment, b - a
          end
          assignment.numbers.each do |number|
            assert number >= state.original_next
            assert number <= state.max_value
            occupancy[assignment.key].each { |range| refute range.contains?(number) }
          end
        end

        all_numbers = plan.assignments.flat_map(&:numbers)
        assert_equal all_numbers.size, all_numbers.uniq.size
      end
    end
  end
end
