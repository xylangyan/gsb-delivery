# frozen_string_literal: true

module Zip
  module Package
    # The immutable set of claim cards and machine-side lookup requirements
    # submitted to the packing desk.
    class Catalog
      attr_reader :cards, :lookups

      def initialize(cards, lookups: [])
        @cards = index_cards(cards)
        @lookups = lookups.map do |lookup|
          lookup.kind_of?(LookupRequirement) ? lookup : LookupRequirement.new(**lookup)
        end.freeze
        validate_lookups!
        freeze
      end

      def card(key)
        @cards.fetch(key) do
          raise InvalidCardError, "No claim card with key #{key.inspect}"
        end
      end

      def each_card(&block)
        @cards.each_value(&block)
      end

      def to_h
        { cards: @cards.values.map(&:to_h), lookups: @lookups.map(&:to_h) }
      end

      private

      def index_cards(cards)
        list = cards.map do |card|
          card.kind_of?(Card) ? card : Card.new(**card)
        end

        list.each_with_object({}) do |card, result|
          if result.key?(card.key)
            raise InvalidCardError, "Duplicate claim card key #{card.key.inspect}"
          end

          result[card.key] = card
        end.freeze
      end

      def validate_lookups!
        @lookups.each do |lookup|
          card(lookup.card_key)
          next unless lookup.b?

          if lookup.name.empty?
            raise InvalidLookupError, 'B lookup names must not be empty'
          end
        end
      end
    end
  end
end
