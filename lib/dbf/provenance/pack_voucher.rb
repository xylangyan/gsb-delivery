# frozen_string_literal: true

module DBF
  module Provenance
    # A pack order (清档单) covering one transition of one or two databases
    # of the same batch. Each database gets its own permitted edit actions,
    # but all covered databases share one choice cell (签选格): picking an
    # alternative applies that alternative's actions to every covered
    # database at once, so the cell always takes the same value in both
    # places.
    class PackVoucher
      attr_reader :transitions, :alternatives

      # transitions:  {database_name => transition_index}; transition t
      #               packs volume t into volume t + 1.
      # alternatives: [{database_name => [ops]}, ...], one entry per value
      #               of the shared choice cell; databases missing from an
      #               entry receive no edits under that alternative.
      def initialize(transitions:, alternatives:)
        @transitions = transitions.transform_keys(&:to_s).freeze
        @alternatives = alternatives.map { |alt| alt.transform_keys(&:to_s).freeze }.freeze
        validate!
      end

      def covers?(database, transition)
        transitions[database.to_s] == transition
      end

      def alternative_count
        alternatives.size
      end

      # Ops this voucher grants +database+ under alternative +index+.
      def ops_for(database, index)
        alternatives[index][database.to_s] || []
      end

      private

      def validate!
        raise ArgumentError, 'a pack voucher needs at least one alternative' if alternatives.empty?

        alternatives.each do |alternative|
          unknown = alternative.keys - transitions.keys
          next if unknown.empty?

          raise ArgumentError, "alternative references databases the voucher does not cover: #{unknown.join(', ')}"
        end
      end
    end

    # A genuine successful receipt (真实成功回执): edit operations that
    # certainly happened during one transition, applied after the voucher's
    # edits and before the pack. A receipt that cannot be carried out under
    # a candidate history — for example a ModifyRef naming a record already
    # purged — eliminates that history.
    Receipt = Data.define(:database, :transition, :ops)
  end
end
