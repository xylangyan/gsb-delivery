# frozen_string_literal: true

# Released under the MIT License.

require 'tempfile'

module Multipart
  module Post
    # A local, re-readable copy of a source that may only be read once.
    #
    # Sources are read until +read+ returns +nil+.  Short reads (including a
    # split exactly between CR and LF) are preserved as independent chunks and
    # are never treated as end-of-input.
    class Spool
      class LengthMismatch < StandardError
        attr_reader :expected, :actual

        def initialize(expected, actual)
          @expected = expected
          @actual = actual
          super("source declared #{expected} bytes but yielded #{actual}")
        end
      end

      attr_reader :bytesize

      def initialize(source, temp_dir: nil, expected_length: nil)
        @tempfile = Tempfile.new(["multipart-post-spool", ".bin"], temp_dir)
        @tempfile.binmode
        @bytesize = 0

        begin
          while chunk = read_chunk(source)
            # An empty string is a short read, not end-of-input.  Only nil
            # terminates the spool.
            next if chunk.empty?

            @tempfile.write(chunk)
            @bytesize += chunk.bytesize
          end

          @tempfile.flush
          @tempfile.rewind

          if expected_length && expected_length != @bytesize
            raise LengthMismatch.new(expected_length, @bytesize)
          end
        rescue Exception
          @tempfile.close!
          raise
        end
      end

      def length
        @bytesize
      end
      alias size length

      def local_path
        @tempfile.path
      end
      alias path local_path

      def read(length = nil, outbuf = nil)
        @tempfile.read(length, outbuf)
      end

      def rewind
        @tempfile.rewind
      end

      def close
        return if @closed
        @closed = true
        @tempfile.close!
      end

      def closed?
        @closed ? true : false
      end

      private

      def read_chunk(source)
        source.read(16_384)
      rescue ArgumentError
        # A small source may not accept a length argument.
        source.read
      end
    end
  end
end
