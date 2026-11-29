# frozen_string_literal: true

module Zip
  module Package
    # One selected name option for one claim card.
    class Assignment
      attr_reader :card, :option, :local_index

      def initialize(card, option, local_index)
        @card = card
        @option = option
        @local_index = local_index
        freeze
      end

      def key
        @card.key
      end

      def content
        @card.content
      end

      def primary_name
        @option.primary_name
      end

      def primary_bytes
        @option.primary_bytes
      end

      def fold
        @option.fold
      end

      def b_path
        @option.b_path_utf8
      end

      def cost
        @option.cost
      end

      def to_h
        {
          card_key: @card.key,
          primary_name: @option.primary_name,
          b_path: b_path,
          cost: cost,
          local_index: @local_index
        }
      end

      def inspect
        "#<#{self.class.name} #{key.inspect} #{primary_name.inspect} -> #{b_path.inspect}>"
      end
    end
  end
end
