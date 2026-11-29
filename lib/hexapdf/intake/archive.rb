# -*- encoding: utf-8; frozen_string_literal: true -*-
#
#--
# This file is part of HexaPDF.
#
# HexaPDF - A Versatile PDF Creation and Manipulation Library For Ruby
# Copyright (C) 2014-2026 Thomas Leitner
#
# HexaPDF is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License version 3 as
# published by the Free Software Foundation with the addition of the
# following permission added to Section 15 as permitted in Section 7(a):
# FOR ANY PART OF THE COVERED WORK IN WHICH THE COPYRIGHT IS OWNED BY
# THOMAS LEITNER, THOMAS LEITNER DISCLAIMS THE WARRANTY OF NON
# INFRINGEMENT OF THIRD PARTY RIGHTS.
#
# HexaPDF is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE. See the GNU Affero General Public
# License for more details.
#
# You should have received a copy of the GNU Affero General Public
# License along with HexaPDF. If not, see <http://www.gnu.org/licenses/>.
#
# The interactive user interfaces in modified source and object code
# versions of HexaPDF must display Appropriate Legal Notices, as required
# under Section 5 of the GNU Affero General Public License version 3.
#
# In accordance with Section 7(b) of the GNU Affero General Public
# License, a covered work must retain the producer line in every PDF that
# is created or manipulated using HexaPDF.
#
# If the GNU Affero General Public License doesn't fit your need,
# commercial licenses are available at <https://gettalong.at/hexapdf/>.
#++

require 'hexapdf/error'

module HexaPDF
  module Intake

    # Provides byte-range based, read-only access to an append-only PDF file.
    #
    # The archive never changes the underlying file. It provides random access through #read_at as
    # well as IO-like prefix views through #io. A prefix view presents exactly the first +limit+
    # bytes of the archive while retaining the absolute byte positions of the underlying file, so
    # that the offsets stored in a PDF still point to the correct locations.
    class Archive

      # The number of bytes in the archive.
      attr_reader :size

      # Creates a new archive for the given source.
      #
      # The source can be a file name, a binary string containing the PDF data, an IO object or an
      # object responding to +read_at(offset, length)+ (or +pread+).
      def initialize(source)
        if source.kind_of?(String) && !source.include?("\0") && source.bytesize < 4096 &&
            File.file?(source)
          @source = File.open(source, 'rb')
          @owns_source = true
          @size = @source.size
        elsif source.kind_of?(String)
          @source = source.b
          @size = @source.bytesize
        elsif source.respond_to?(:read_at) || source.respond_to?(:pread)
          @source = source
          @size = source.size
        elsif source.respond_to?(:read) && source.method(:read).arity == 2
          # A byte-range reader with the signature read(offset, length)
          @source = source
          @size = source.size
        elsif source.respond_to?(:read) && source.respond_to?(:seek)
          @source = source
          @source.seek(0, IO::SEEK_END)
          @size = @source.pos
          @source.seek(0, IO::SEEK_SET)
          @owns_source = false
        else
          raise ArgumentError, "Unsupported archive source #{source.class}"
        end
      end

      # Reads +length+ bytes starting at the given absolute +offset+. Returns a binary string that
      # may be shorter than requested if the end of the archive is reached.
      def read_at(offset, length)
        return ''.b if offset >= @size || length <= 0
        length = @size - offset if offset + length > @size

        case @source
        when String
          @source.byteslice(offset, length).to_s.b
        else
          if @source.respond_to?(:read_at)
            @source.read_at(offset, length).to_s.b
          elsif @source.respond_to?(:pread)
            @source.pread(length, offset).to_s.b
          elsif @source.method(:read).arity == 2
            @source.read(offset, length).to_s.b
          else
            read_from_io(offset, length)
          end
        end
      end

      # Returns an IO-like reader for the first +limit+ bytes of the archive.
      def io(limit: @size)
        Reader.new(self, limit)
      end

      # Closes the archive and releases the underlying file if it was opened by the archive.
      def close
        @source.close if @owns_source && @source.respond_to?(:close)
        @owns_source = false
        self
      end

      private

      # Reads from a plain IO object that doesn't support positional reads.
      def read_from_io(offset, length)
        @source.seek(offset, IO::SEEK_SET)
        @source.read(length).to_s.b
      end

      # An IO-like view on the first +limit+ bytes of an Archive.
      #
      # All positions are absolute positions in the underlying archive. Reads never return data
      # beyond the limit and seeking beyond the limit is allowed (a subsequent read simply returns
      # nothing).
      class Reader

        # The current absolute position.
        attr_reader :pos

        # The number of accessible bytes.
        attr_reader :limit

        def initialize(archive, limit)
          @archive = archive
          @limit = limit
          @pos = 0
        end

        # Sets the current position. Only the position assignment form is supported.
        def pos=(value)
          @pos = value
        end

        # Moves the current position according to the given +whence+ and returns the new position.
        def seek(offset, whence = IO::SEEK_SET)
          @pos = case whence
                 when IO::SEEK_SET then offset
                 when IO::SEEK_CUR then @pos + offset
                 when IO::SEEK_END then @limit + offset
                 else raise ArgumentError, "Invalid whence #{whence}"
                 end
          @pos = 0 if @pos < 0
          @pos
        end

        # Returns +true+ if the current position is at or beyond the limit.
        def eof?
          @pos >= @limit
        end

        # Reads up to +length+ bytes from the current position and advances it.
        #
        # If +length+ is +nil+, everything from the current position to the limit is returned. If
        # an +outbuf+ is given, it is cleared and filled with the read data.
        def read(length = nil, outbuf = nil)
          available = @limit - @pos
          available = 0 if available < 0
          length = available if length.nil? || length > available
          data = @archive.read_at(@pos, length)
          @pos += data.bytesize
          if outbuf
            outbuf.replace(data)
            outbuf
          else
            data
          end
        end

        # Reads from the current position until the end of the limit.
        def read_all
          read
        end

        # Returns +true+ (IO compatibility).
        def binmode
          self
        end

        # Returns +true+ (IO compatibility).
        def binmode?
          true
        end

        # Does nothing (IO compatibility).
        def close
          nil
        end

        # Does nothing (IO compatibility).
        def flush
          self
        end

        # Rewinds to the start.
        def rewind
          @pos = 0
          0
        end

      end

    end

  end
end
