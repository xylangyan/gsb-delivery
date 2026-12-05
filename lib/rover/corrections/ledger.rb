module Rover
  module Corrections
    # Public facade for two published views of the same original tables.
    class Ledger
      attr_reader :sources, :views

      def initialize(sources:, views:)
        @sources = sources
        @views = views
      end

      def ledger(signatures: [], allowances: [], corrections: [])
        Planner.new(
          views: views,
          sources: sources,
          requests: corrections,
          signatures: signatures,
          allowances: allowances
        ).solve
      end

      def read(view_name, left_row, right_row, column, edits: [])
        view = views.find { |v| v.name == view_name.to_s }
        raise ArgumentError, "Missing view: #{view_name}" unless view

        view.read(left_row, right_row, column,
                  state: edits.empty? ? nil : State.new(sources, edits))
      end
    end
  end
end
