# frozen_string_literal: true
module Stupidedi
  module Recovery
    #
    # A complete, readable envelope interpretation: a roll that can be
    # recognized by the current transaction definition and therefore released
    # from the warehouse.
    #
    class Roll
      # @return [Array<Reader::SegmentTok, Substitution>] every segment, in
      #   source order, with any worn segment filled by an approved substitute
      attr_reader :segments

      # @return [Array<Symbol>] loop assigned to each anchor, in source order
      attr_reader :anchors

      # @return [Hash{Symbol => Symbol}] loop name => optional code used in it
      attr_reader :used_codes

      # @return [Numeric] total approval fee of this interpretation
      attr_reader :fee

      # @return [Integer] source bytes read through the end of this roll
      attr_accessor :bytes_read

      # @return [Integer] zero-based ordinal of this roll within the archive
      attr_accessor :index

      def initialize(segments, anchors, used_codes, fee)
        @segments, @anchors, @used_codes, @fee =
          segments, anchors, used_codes, fee
        @bytes_read = 0
        @index      = 0
      end

      # @return [String] the readable, re-serialized envelope
      def to_x12(separators)
        @segments.map { |segment| segment.to_x12(separators) }.join
      end

      # @return [Array<Substitution>] every worn position and the substitute
      #   material approved there, in source order
      def substitutions
        @segments.select { |segment| segment.is_a?(Substitution) }
      end

      # @return [Array<Integer>] true source offset of every segment boundary
      def segment_offsets
        @segments.map { |segment| segment.position.offset }
      end

      # Two rolls have a different attribution when they assign the same
      # physical anchors to different loops or fill different worn positions.
      #
      # @return [Array] a stable identity of this interpretation
      def attribution
        [@anchors.dup,
         @used_codes.dup,
         substitutions.map { |s| [s.code, s.position.offset] }]
      end

      # @return [Boolean] whether both rolls are interchangeable as evidence
      def same_attribution?(other)
        attribution == other.attribution
      end
    end
  end
end
