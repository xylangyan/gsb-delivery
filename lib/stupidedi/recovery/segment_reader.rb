# frozen_string_literal: true
module Stupidedi
  module Recovery
    #
    # Reads the raw segments of an envelope while preserving their true
    # source {Reader::Position}. A segment whose starting offset was handed
    # over as a worn position is returned as a {WearTok} instead of being
    # tokenized: its boundaries and separators are still trusted, so only
    # the unreadable identifier and elements are withheld.
    #
    class SegmentReader
      # @return [Reader::TokenReader]
      attr_reader :token_reader

      # @return [Definition]
      attr_reader :definition

      # @return [Set<Integer>] source offsets where worn segments begin
      attr_reader :worn_offsets

      def initialize(token_reader, definition, worn_offsets = [])
        @token_reader = token_reader
        @definition   = definition
        @worn_offsets = worn_offsets.map(&:to_i).to_set
      end

      # @group Constructors
      #########################################################################

      # Build a reader from a String, IO, or existing {Reader::TokenReader}.
      #
      # @param worn [Array<Integer>] source offsets of worn segments
      def self.build(source, definition, worn = [], separators = Reader::Separators.default)
        token_reader =
          if source.is_a?(Reader::TokenReader)
            source
          else
            Reader::TokenReader.new(Reader::Input.build(source), separators)
          end

        new(token_reader, definition, worn)
      end

      # @endgroup
      #########################################################################

      def empty?
        @token_reader.empty?
      end

      # @return [Reader::Either<Reader::Result<SegmentTok, WearTok>>]
      def read_segment
        skipped = @token_reader.consume_control_chars

        skipped.flatmap do |reader|
          if reader.empty?
            return Reader::Result.failure("reached end of input", reader.input, false)
          end

          if @worn_offsets.include?(reader.input.offset)
            read_wear(reader)
          else
            reader.read_segment.flatmap do |token, remainder|
              Reader::Result.success(token, rebind(remainder))
            end
          end
        end
      end

      private

      # Read from the start of a worn segment up to and including its
      # (trusted) segment terminator, without interpreting any bytes.
      def read_wear(reader)
        terminator = reader.separators.segment
        distance   = reader.input.index(terminator)

        if distance.nil?
          return Reader::Result.failure(
            "reached end of input before finding segment terminator",
            reader.input, false)
        end

        start_position = reader.input.position
        remaining      = reader.input.drop(distance + 1)
        remainder      = reader.copy(:input => remaining)
        wear           = WearTok.new(start_position, remaining.position)

        Reader::Result.success(wear, rebind(remainder))
      end

      def rebind(token_reader)
        SegmentReader.new(token_reader, @definition, @worn_offsets)
      end
    end
  end
end
