# frozen_string_literal: true

module DBF
  module Audit
    # One complete "real experience": the actual pass/fail outcome of every
    # gate for every item at every shift. A history always spans every shift,
    # so one history can witness conclusions for both shifts at once. It never
    # rewrites recorded bytes; it only fills in conclusions that the tables or
    # slips left open.
    class History
      # @param assignments [Hash] shift => item_number => Array<Boolean> (per gate)
      def initialize(assignments)
        @assignments = assignments
      end

      def gate_value(shift, item_number, gate)
        @assignments.fetch(shift.to_sym).fetch(item_number).fetch(gate)
      end

      def passes_gate?(shift, item_number, gate)
        gate_value(shift, item_number, gate) == true
      end

      def both_pass?(shift, item_number, gates)
        gates.times.all? { |gate| passes_gate?(shift, item_number, gate) }
      end

      def items_passing_gate(shift, gate, item_numbers)
        item_numbers.select { |item_number| passes_gate?(shift, item_number, gate) }
      end

      def both_pass_items(shift, item_numbers, gates)
        item_numbers.select { |item_number| both_pass?(shift, item_number, gates) }
      end

      def to_h
        deep_dup(@assignments)
      end

      def key
        @assignments.map { |shift, by_item| [shift, item_keys(by_item)] }.sort
      end

      def ==(other)
        other.is_a?(History) && key == other.key
      end
      alias eql? ==

      def hash
        key.hash
      end

      private

      def item_keys(by_item)
        by_item.map { |item, values| [item, value_bits(values)] }.sort
      end

      def value_bits(values)
        values.map { |value| value ? 1 : 0 }
      end

      def deep_dup(assignments)
        assignments.transform_values { |by_item| dup_item_values(by_item) }
      end

      def dup_item_values(by_item)
        by_item.transform_values(&:dup)
      end
    end
  end
end
