# frozen_string_literal: true
module Stupidedi
  module Recovery
    #
    # One viable interpretation of an envelope prefix.
    #
    # Because the loops are optional, ordered, and each begins with the same
    # mandatory anchor shape, reading an anchor does not identify its loop.
    # A new hypothesis is therefore spawned for every loop the anchor could
    # legally begin. Likewise, a worn segment spawns one hypothesis per
    # approved substitute material that the current loop permits.
    #
    # A hypothesis is immutable: every transition returns a new hypothesis,
    # so the viable prefix interpretations can all be retained until the
    # closing segment forces a decision.
    #
    class Hypothesis
      # @return [Array<Symbol>] loop name assigned to each anchor, in order
      attr_reader :anchors

      # @return [Hash{Symbol => Symbol}] loop name => optional code used in it
      attr_reader :used_codes

      # @return [Array<Reader::SegmentTok, Substitution>] segments read so far
      attr_reader :segments

      # @return [Numeric] cumulative approval fee
      attr_reader :fee

      def initialize(anchors, used_codes, segments, fee)
        @anchors, @used_codes, @segments, @fee =
          anchors, used_codes, segments, fee
      end

      # @group Constructors
      #########################################################################

      # @return [Hypothesis] an empty interpretation at the opening segment
      def self.start(header_segment)
        new([], {}, [header_segment], 0)
      end

      # @endgroup
      #########################################################################

      # @return [Symbol, nil] the loop most recently opened
      def current_loop
        @anchors.last
      end

      # @return [Boolean] whether an anchor has already been assigned to loop
      def loop_open?(loop_name)
        @anchors.include?(loop_name)
      end

      # Apply a concrete, fully legible segment.
      #
      # @return [Array<Hypothesis>] zero or more successor hypotheses
      def apply(segment_tok, definition)
        if definition.anchor?(segment_tok)
          anchor_successors(segment_tok, definition)
        elsif definition.allowed?(segment_tok.id)
          code_successors(segment_tok.id, segment_tok, definition, 0)
        else
          []
        end
      end

      # Apply a worn segment by trying every approved substitute material.
      #
      # @return [Array<Hypothesis>] zero or more successor hypotheses
      def apply_wear(wear_tok, definition)
        definition.substitute_codes.flat_map do |code|
          fee = definition.fee(code)
          substitution =
            Substitution.new(code, wear_tok.position, wear_tok.remainder, fee)

          code_successors(code, substitution, definition, fee)
        end
      end

      # @return [Roll] a closed, complete envelope interpretation
      def close(footer_segment)
        Roll.new(@segments + [footer_segment], @anchors.dup,
                 @used_codes.dup, @fee)
      end

      protected

      # Reading an anchor may start any loop that has not already started and
      # whose position in the fixed loop order is after the current loop. The
      # first anchor may start either loop because the earlier loop is
      # optional.
      def anchor_successors(segment_tok, definition)
        definition.loops.filter_map do |loop|
          name = loop[:name]

          next if loop_open?(name)
          next unless current_loop.nil? || after?(name, current_loop, definition)

          Hypothesis.new(@anchors + [name], @used_codes.dup,
                         @segments + [segment_tok], @fee)
        end
      end

      # A loop-specific segment is legal only inside its own loop, while that
      # loop is the most recently opened one and before its single optional
      # segment has been used.
      def code_successors(code, segment, definition, added_fee)
        loop_name = definition.loop_for(code)

        if loop_name == current_loop && !@used_codes.key?(loop_name)
          [Hypothesis.new(@anchors.dup,
                          @used_codes.merge(loop_name => code),
                          @segments + [segment],
                          @fee + added_fee)]
        else
          []
        end
      end

      def after?(candidate, current, definition)
        index_of(candidate, definition) > index_of(current, definition)
      end

      def index_of(loop_name, definition)
        definition.loops.index { |loop| loop[:name] == loop_name }
      end
    end
  end
end
