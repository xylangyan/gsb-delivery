# frozen_string_literal: true

module Zip
  module Package
    # "The central-directory record for +before+ must precede the one for
    # +after+." Both values are claim-card keys.
    class OrderConstraint
      attr_reader :before, :after

      def initialize(before:, after:)
        @before = before
        @after = after
        if @before == @after
          raise InvalidOrderError, "A card cannot be ordered before itself: #{@before.inspect}"
        end

        freeze
      end

      def to_h
        { before: @before, after: @after }
      end

      def inspect
        "#<#{self.class.name} #{@before.inspect} before #{@after.inspect}>"
      end
    end
  end
end
