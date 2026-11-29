# frozen_string_literal: true

module Zip
  module Package
    # The result of a successful solve: one assignment per card, in local
    # (delivery) order, plus the matching central-directory order.
    class Selection
      attr_reader :assignments, :central_assignments

      def initialize(assignments, central_assignments)
        @assignments = assignments.freeze
        @central_assignments = central_assignments.freeze
        freeze
      end

      def central
        @central_assignments
      end

      def total_cost
        @assignments.sum(&:cost)
      end

      def by_key
        @assignments.each_with_object({}) do |assignment, result|
          result[assignment.key] = assignment
        end
      end

      def local_order
        @assignments.map(&:key)
      end

      def central_order
        @central_assignments.map(&:key)
      end

      def to_h
        {
          total_cost: total_cost,
          local_order: local_order,
          central_order: central_order,
          assignments: @assignments.map(&:to_h)
        }
      end

      def inspect
        "#<#{self.class.name} cost=#{total_cost} local=#{local_order.inspect} " \
          "central=#{central_order.inspect}>"
      end
    end
  end
end
