# frozen_string_literal: true
module Stupidedi
  module Recovery
    #
    # Drives a {SegmentReader} into an {Archive}, one segment at a time.
    #
    # A single ingestor can be fed a complete source in one call, or fed an
    # envelope prefix and later a tail piece. Prefixes can be sealed while the
    # tail is out for delivery and resumed without re-reading any source byte.
    #
    class Ingestor
      # @return [Definition]
      attr_reader :definition

      # @return [Archive]
      attr_reader :archive

      def initialize(definition, worn: [], separators: Reader::Separators.default,
                     archive: nil, origin: 0)
        @definition  = definition
        @worn        = worn
        @separators  = separators
        @origin      = origin
        @archive     = archive || Archive.new(definition)
      end

      # @group Constructors
      #########################################################################

      # @return [Ingestor]
      def self.build(fees: { PA: 2, PB: 1 }, **options)
        new(Definition.new(fees: fees), **options)
      end

      # @endgroup
      #########################################################################

      # Ingest a complete source (String or IO) and publish the archive.
      #
      # @return [Archive]
      def receive(source)
        drain(build_reader(source))
        @archive.publish
      end

      # Ingest an envelope prefix and seal its viable interpretations under
      # `key` so the source need not be retained while the tail is pending.
      #
      # @return [Integer] number of viable prefix interpretations sealed
      def receive_prefix(source, key, origin: @origin)
        drain(build_reader(source, origin))
        @archive.seal!(key)
      end

      # Ingest a tail piece, resuming from a prefix previously sealed under
      # `key`, then publish the archive.
      #
      # @return [Archive]
      def receive_tail(source, key, origin: nil)
        @archive.resume!(key)
        tail_origin = origin || @archive.bytes_read
        drain(build_reader(source, tail_origin))
        @archive.publish
      end

      # @return [Array<Hypothesis>] viable interpretations before the tail
      def viable_prefixes
        @archive.prefixes
      end

      private

      def build_reader(source, origin = @origin)
        input =
          if origin.zero?
            Reader::Input.build(source)
          elsif source.is_a?(IO)
            Reader::FileInput.new(source, origin)
          else
            Reader::DelegatedInput.new(source, origin, 1, 1)
          end

        token_reader = Reader::TokenReader.new(input, @separators)
        SegmentReader.new(token_reader, @definition, @worn)
      end

      def drain(reader)
        until reader.empty?
          outcome = reader.read_segment

          unless outcome.defined?
            # A non-fatal failure is an expected end of readable input.
            raise outcome.reason if outcome.fatal?

            return @archive
          end

          outcome.map do |token, remainder|
            @archive.ingest(token)
            @archive.note_position(token)
            reader = remainder
          end
        end

        @archive
      end
    end
  end
end
