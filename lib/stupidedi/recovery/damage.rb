# frozen_string_literal: true
module Stupidedi
  module Recovery
    #
    # A worn segment whose original bytes cannot be read. Its boundaries and
    # separators are still trustworthy, so its position in the source stream
    # is known even though its identifier and elements are not.
    #
    class WearTok
      # @return [Reader::Position] position of the worn segment in the source
      attr_reader :position

      # @return [Reader::Position] position immediately after the segment
      attr_reader :remainder

      def initialize(position, remainder)
        @position, @remainder = position, remainder
      end

      def worn?
        true
      end
    end

    #
    # A worn segment that has been filled with an approved substitute
    # segment. It remembers the original worn position and the fee that was
    # charged for using the substitute material.
    #
    class Substitution
      # @return [Symbol] substitute segment identifier, e.g. :PA
      attr_reader :code

      # @return [Reader::Position] original position of the worn segment
      attr_reader :position

      # @return [Reader::Position] position immediately after the worn segment
      attr_reader :remainder

      # @return [Numeric] approval fee charged for this substitution
      attr_reader :fee

      # @return [Array<Reader::SimpleElementTok>] elements carried by the
      #   substitute segment (empty when only the identifier is permitted)
      attr_reader :element_toks

      def initialize(code, position, remainder, fee, element_toks = [])
        @code, @position, @remainder, @fee, @element_toks =
          code, position, remainder, fee, element_toks
      end

      def worn?
        true
      end

      def substitution?
        true
      end

      def id
        @code
      end

      def to_x12(separators)
        if @element_toks.empty?
          "#{@code}#{separators.segment}"
        else
          elements = @element_toks.map { |e| e.to_x12(separators) }
          "#{[@code, *elements].join(separators.element)}#{separators.segment}"
        end
      end
    end
  end
end
