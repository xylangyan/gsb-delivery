# frozen-string-literal: true

require "down/errors"

module Down
  # Splits a single stream of chunks into multiple independent readers. The
  # upstream enumerator is retrieved only once, and retrieved content is kept
  # in an in-memory buffer only as long as at least one active reader might
  # still need it.
  #
  # Each reader holds a position in absolute byte numbers. A reader can retain
  # a position with a marker, which keeps all content from that position
  # buffered until the marker is released. This allows readers to revisit a few
  # positions without keeping the whole file, which is essential when the file
  # can be larger than the available temporary storage.
  #
  # The buffer has an optional size limit. When filling the buffer would exceed
  # it, and the oldest retained position prevents the required content from
  # being buffered, a Down::BufferFull is raised instead of silently advancing
  # the stream or pretending that end of file was reached.
  class StreamFanout
    # Maximum number of bytes buffered by default.
    DEFAULT_MAX_BUFFER_SIZE = 64 * 1024 * 1024 #: Integer

    # @rbs @chunks: _Each[String] & Object
    # @rbs @on_close: (^() -> void | (_Callable & Object))?
    # @rbs @max_buffer_size: Integer?
    # @rbs @buffer: String
    # @rbs @buffer_start: Integer
    # @rbs @stored_bytes: Integer
    # @rbs @readers: Hash[Integer, StreamFanout::Reader]
    # @rbs @markers: Hash[Integer, Integer]
    # @rbs @next_reader_id: Integer
    # @rbs @next_marker_id: Integer
    # @rbs @chunks_fiber: Fiber?
    # @rbs @fiber_started: bool
    # @rbs @pending_chunk: String?
    # @rbs @closed: bool

    #: (chunks: _Each[String] & Object, ?on_close: (^() -> void | (_Callable & Object))?, ?max_buffer_size: Integer?) -> void
    def initialize(chunks:, on_close: nil, max_buffer_size: DEFAULT_MAX_BUFFER_SIZE)
      @chunks          = chunks
      @on_close        = on_close
      @max_buffer_size = max_buffer_size
      @buffer          = String.new(encoding: Encoding::BINARY)
      @buffer_start    = 0
      @stored_bytes    = 0
      @readers         = {}
      @markers         = {}
      @next_reader_id  = 0
      @next_marker_id  = 0
      @chunks_fiber    = nil
      @fiber_started   = false
      @pending_chunk   = nil
      @closed          = false
    end

    # Opens a new independent reader positioned at the beginning of the stream.
    #: () -> StreamFanout::Reader
    def open_reader
      ensure_open!

      reader = Reader.new(self, @next_reader_id)
      @next_reader_id += 1
      @readers[reader.id] = reader
      reader
    end

    # Returns the absolute byte range currently held in the buffer.
    #: () -> [Integer, Integer]
    def buffered_range
      [@buffer_start, @stored_bytes]
    end

    # Returns the number of bytes currently held in the buffer.
    #: () -> Integer
    def buffered_bytes
      @buffer.bytesize
    end

    # Returns the maximum number of bytes the buffer is allowed to hold, or nil
    # when buffering is unlimited.
    #: () -> Integer?
    def max_buffer_size
      @max_buffer_size
    end

    # Returns the number of bytes retrieved from the upstream so far,
    # including bytes already discarded from the buffer.
    #: () -> Integer
    def bytes_read
      @stored_bytes
    end

    # Returns whether the whole stream has been retrieved.
    #: () -> bool
    def eof?
      !chunks_fiber.alive?
    end

    # Returns whether the fanout itself was closed.
    #: () -> bool
    def closed?
      @closed
    end

    # Closes the fanout, terminating chunk retrieval and releasing the buffer.
    # Readers that are still open become unusable.
    #: () -> void
    def close
      return if @closed

      fiber = @chunks_fiber || chunks_fiber
      if fiber.alive?
        fiber.resume unless @fiber_started # reach the first Fiber.yield
        fiber.resume(:terminate) if fiber.alive?
      end

      @readers.each_value(&:mark_closed)
      @readers.clear
      @markers.clear
      @buffer.clear
      @closed = true
    end

    private

    # Number of bytes retrieved from the upstream so far.
    #: Integer
    attr_reader :stored_bytes

    # Reads up to the given number of bytes for the reader, as a binary string.
    # Returns nil at end of file.
    #: (StreamFanout::Reader reader, Integer? length, String? outbuf) -> String?
    def read_bytes(reader, length, outbuf)
      ensure_open!
      reader.ensure_open!

      if length.nil?
        fill_while { !eof? }
        data = slice(reader.pos, @stored_bytes - reader.pos)
        reader.advance(data.bytesize)
      elsif length == 0
        data = ""
      else
        fill_until(reader.pos + length)
        available = @stored_bytes - reader.pos
        size      = [length, available].min
        data      = slice(reader.pos, size)
        reader.advance(size)
        if data.empty?
          assign_outbuf(outbuf, String.new(encoding: Encoding::BINARY)) if outbuf
          return nil
        end
      end

      assign_outbuf(outbuf, data)
    end

    # Reads at most the given number of readily available bytes for the reader,
    # retrieving one more chunk when the buffer holds nothing for it. Raises
    # EOFError at end of file.
    #: (StreamFanout::Reader reader, Integer maxlen, String? outbuf) -> String
    def readpartial_bytes(reader, maxlen, outbuf)
      ensure_open!
      reader.ensure_open!

      return assign_outbuf(outbuf, String.new(encoding: Encoding::BINARY)) if maxlen == 0

      if reader.pos >= @stored_bytes
        raise EOFError, "end of file reached" if eof?

        fill_chunk
      end

      size = [maxlen, @stored_bytes - reader.pos].min
      data = slice(reader.pos, size)
      reader.advance(size)

      assign_outbuf(outbuf, data)
    end

    # Reads one line for the reader, ending at the separator. The separator is
    # removed from the result when chomping is enabled.
    #: (StreamFanout::Reader reader, String? separator, Integer? limit, boolish chomp) -> String?
    def read_line(reader, separator, limit, chomp)
      ensure_open!
      reader.ensure_open!

      start = reader.pos

      loop do
        stop, terminated_by_separator = find_line_end(reader.pos, separator, limit)

        if stop
          consumed = stop - start
          line     = slice(start, consumed)
          line     = chomp_line(line, separator) if chomp && terminated_by_separator
          reader.advance(consumed) # position crosses the original bytes even when chomped
          return line
        end

        break if eof?

        previous = @stored_bytes
        fill_while { @stored_bytes == previous && !eof? }
      end

      if reader.pos < @stored_bytes
        line = slice(start, @stored_bytes - start)
        # a final segment at end of file without a separator is never chomped
        reader.advance(line.bytesize)
        line
      end
    end

    # Finds the absolute position just past the next line ending after the
    # given position, together with whether that position was reached through
    # the separator rather than the byte limit.
    #: (Integer position, String? separator, Integer? limit) -> [Integer, bool]?
    def find_line_end(position, separator, limit)
      available = @stored_bytes - position
      range_length =
        if limit && limit >= 0 && limit < available
          limit
        else
          available
        end

      if separator
        region = @buffer.byteslice(offset(position), range_length).to_s

        if separator.empty?
          index = region.index("\n\n")
          return [position + index + 2, true] if index
        else
          index = region.index(separator.b)
          return [position + index + separator.bytesize, true] if index
        end
      end

      return [position + limit, false] if limit && limit >= 0 && available >= limit

      nil
    end

    # Removes the trailing separator, matching IO#gets(chomp: true). Only
    # called for segments that actually ended with the separator.
    #: (String line, String? separator) -> String
    def chomp_line(line, separator)
      return line.chomp("") if separator && separator.empty?
      return line.chomp if separator.nil? || separator == "\n"

      line.chomp(separator.b)
    end

    # Retains the given absolute position and returns a marker id.
    #: (Integer position) -> Integer
    def add_marker(position)
      ensure_open!

      id = @next_marker_id
      @next_marker_id += 1
      @markers[id] = position
      id
    end

    # Releases a previously retained position.
    #: (Integer id) -> void
    def release_marker(id)
      @markers.delete(id)
      trim_buffer
    end

    # Removes a reader from the fanout. The upstream stream stays open while
    # any other reader is still active.
    #: (StreamFanout::Reader reader) -> void
    def close_reader(reader)
      return unless @readers.delete(reader.id)

      reader.mark_closed
      trim_buffer
    end

    # Retrieves chunks until content up to the given absolute position is
    # buffered, or end of file is reached.
    #: (Integer position) -> void
    def fill_until(position)
      fill_chunk while @stored_bytes < position && !eof?
    end

    # Retrieves chunks while the given block returns true.
    #: () { () -> boolish } -> void
    def fill_while
      fill_chunk while yield && !eof?
    end

    # Retrieves and buffers the next chunk. The chunk is held back instead of
    # being lost when the buffer limit prevents it from being stored.
    #: () -> void
    def fill_chunk
      return if eof?

      trim_buffer

      chunk = @pending_chunk || retrieve_chunk
      return if chunk.nil?

      if @max_buffer_size && @buffer.bytesize + chunk.bytesize > @max_buffer_size
        @pending_chunk = chunk
        raise BufferFull, "stream buffer limit of #{@max_buffer_size} bytes exceeded; release a retained position before reading further"
      end

      @pending_chunk = nil
      @buffer << chunk
      @stored_bytes += chunk.bytesize
    end

    # Discards buffered prefixes that no reader or marker can reach anymore.
    #: () -> void
    def trim_buffer
      positions = @readers.values.map(&:pos)
      positions.concat(@markers.values)
      cutoff = positions.min || @stored_bytes

      return if cutoff <= @buffer_start

      removable = cutoff - @buffer_start
      # the buffer is binary-encoded, so character indices are byte indices
      @buffer.slice!(0, removable)
      @buffer_start = cutoff
    end

    # Returns the buffered bytes for the given absolute range.
    #: (Integer position, Integer length) -> String
    def slice(position, length)
      return String.new(encoding: Encoding::BINARY) if length <= 0

      @buffer.byteslice(position - @buffer_start, length).to_s
    end

    # Converts an absolute position to a buffer index.
    #: (Integer position) -> Integer
    def offset(position)
      position - @buffer_start
    end

    # Assigns read data to the given buffer, preserving its encoding.
    #: (String? outbuf, String data) -> String
    def assign_outbuf(outbuf, data)
      if outbuf
        encoding = outbuf.encoding
        outbuf.replace(data)
        outbuf.force_encoding(encoding)
        outbuf
      else
        data
      end
    end

    # Returns the next non-empty chunk, or nil when the stream has ended.
    #: () -> String?
    def retrieve_chunk
      @fiber_started = true

      loop do
        chunk = chunks_fiber.resume
        return nil unless chunks_fiber.alive?
        next if chunk == ""

        chunk = chunk.b if chunk.encoding != Encoding::BINARY
        return chunk
      end
    end

    # Creates the fiber wrapping the upstream enumerator.
    #: () -> Fiber
    def chunks_fiber
      @chunks_fiber ||= Fiber.new do
        begin
          @chunks.each do |chunk|
            action = Fiber.yield chunk
            break if action == :terminate
          end
        ensure
          @on_close&.call
        end
      end
    end

    # Raises if the fanout was closed.
    #: () -> void
    def ensure_open!
      raise IOError, "closed stream" if @closed
    end

    # Independent reader of a Down::StreamFanout. Readers never interact with
    # each other; closing one doesn't close the upstream stream or discard
    # content another reader is still using.
    class Reader
      # @rbs @fanout: StreamFanout
      # @rbs @id: Integer
      # @rbs @pos: Integer
      # @rbs @closed: bool

      #: (StreamFanout fanout, Integer id) -> void
      def initialize(fanout, id)
        @fanout = fanout
        @id     = id
        @pos    = 0
        @closed = false
      end

      attr_reader :id #: Integer
      attr_reader :pos #: Integer

      alias tell pos

      #: (?Integer? length, ?String? outbuf) -> String?
      def read(length = nil, outbuf = nil)
        length = length&.to_int
        outbuf = outbuf&.to_str
        @fanout.send(:read_bytes, this_reader, length, outbuf)
      end

      #: (?String? separator_or_limit, ?Integer? limit, ?chomp: boolish) -> String?
      def gets(separator_or_limit = $/, limit = nil, chomp: false)
        separator = separator_or_limit.is_a?(Integer) ? $/ : separator_or_limit
        limit     = separator_or_limit if separator_or_limit.is_a?(Integer)
        @fanout.send(:read_line, this_reader, separator, limit, chomp)
      end

      #: (?Integer? maxlen, ?String? outbuf) -> String
      def readpartial(maxlen = nil, outbuf = nil)
        maxlen = maxlen ? maxlen.to_int : 16 * 1024
        outbuf = outbuf&.to_str
        @fanout.send(:readpartial_bytes, this_reader, maxlen, outbuf)
      end

      # Retains the reader's current position so that it stays readable until
      # the returned marker is released.
      #: () -> Marker
      def retain
        ensure_open!
        Marker.new(@fanout, @fanout.send(:add_marker, @pos), @pos)
      end

      # Moves the reader back to a retained position, or to any absolute
      # position still present in the buffer. Raises IOError if the position
      # was already discarded.
      #: (Marker | Integer position) -> Integer
      def seek(position)
        ensure_open!

        position = position.position if position.is_a?(Marker)
        start, stop = @fanout.buffered_range

        unless position >= start && position <= stop
          raise IOError, "position #{position} is no longer buffered (buffered range: #{start}...#{stop})"
        end

        @pos = position
      end

      # Returns whether end of file was reached by this reader.
      #: () -> bool
      def eof?
        ensure_open!
        @fanout.send(:ensure_open!)
        @pos >= @fanout.send(:stored_bytes) && @fanout.eof?
      end

      # Closes this reader without touching readers that are still active.
      #: () -> void
      def close
        @fanout.send(:close_reader, this_reader)
      end

      #: () -> bool
      def closed?
        @closed
      end

      #: () -> void
      def mark_closed
        @closed = true
      end

      #: () -> void
      def ensure_open!
        raise IOError, "closed stream" if @closed
      end

      #: (Integer amount) -> void
      def advance(amount)
        @pos += amount
      end

      private

      #: () -> Reader
      def this_reader
        self
      end
    end

    # Token for a retained position. Releasing it allows the buffered prefix at
    # that position to be discarded once nobody else needs it.
    class Marker
      # @rbs @fanout: StreamFanout
      # @rbs @id: Integer
      # @rbs @position: Integer
      # @rbs @released: bool

      #: (StreamFanout fanout, Integer id, Integer position) -> void
      def initialize(fanout, id, position)
        @fanout   = fanout
        @id       = id
        @position = position
        @released = false
      end

      attr_reader :id #: Integer
      attr_reader :position #: Integer

      #: () -> void
      def release
        return if @released

        @fanout.send(:release_marker, @id)
        @released = true
      end

      #: () -> bool
      def released?
        @released
      end

      #: () -> void
      def close
        release
      end
    end
  end
end
