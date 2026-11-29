# frozen_string_literal: true

module Zip
  module Package
    # Declarative definition of one delivery package. All parts can be built
    # directly from plain Ruby values:
    #
    #   Zip::Package::Specification.new(
    #     cards: [
    #       { key: 'P', content: 'p', options: [{ primary_name: 'ÉTAT.TXT',
    #                                            b_path: 'signed/daily.txt' }] }
    #     ],
    #     lookups: [{ machine: :a, name: 'ÉTAT.TXT', card_key: 'P' }],
    #     order: [{ before: 'P', after: 'R' }]
    #   )
    #
    # A card is identified by +key+. The card's content is the exact bytes
    # delivered for that claim card.
    class Specification
      attr_reader :catalog, :order

      def initialize(cards:, lookups: [], order: [])
        @catalog = Catalog.new(cards, lookups: lookups)
        @order = order.map do |constraint|
          constraint.kind_of?(OrderConstraint) ? constraint : OrderConstraint.new(**constraint)
        end.freeze
        freeze
      end

      def selector
        Selector.new(@catalog, order: @order)
      end

      def solve!
        selector.solve!
      end

      def to_h
        @catalog.to_h.merge(order: @order.map(&:to_h))
      end
    end
  end
end
