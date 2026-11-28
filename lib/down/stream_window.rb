# frozen-string-literal: true

require "down/stream_fanout"

module Down
  # Opens two small reading windows over a single downloaded stream:
  #
  # * a text window that hands out whole lines in the given text encoding,
  #   only once a complete line ending has been retrieved
  # * a byte window that reads the original bytes, and may stop in the middle
  #   of a multibyte character for byte-by-byte verification
  #
  # The upstream enumerator is consumed once through a Down::StreamFanout.
  # Closing one window never closes the network stream or the shared buffer
  # while the other window is still active.
  class StreamWindow
    # @rbs @fanout: StreamFanout
    # @rbs @text_window: Window
    # @rbs @byte_window: Window
    # @rbs @upstream_close_count: Integer
    # @rbs @on_close: (^() -> void | (_Callable & Object))?

    #: (chunks: _Each[String] & Object, ?on_close: (^() -> void | (_Callable & Object))?, ?max_buffer_size: Integer?, ?encoding: (String | Encoding)) -> void
    def initialize(chunks:, on_close: nil, max_buffer_size: StreamFanout::DEFAULT_MAX_BUFFER_SIZE, encoding: "utf-8")
      @on_close               = on_close
      @upstream_close_count  = 0
      @fanout                = StreamFanout.new(
        chunks:          chunks,
        max_buffer_size: max_buffer_size,
        on_close:        -> {
          @upstream_close_count += 1
          @on_close&.call
        },
      )
      @text_window = Window.new(@fanout.open_reader, encoding: encoding)
      @byte_window = Window.new(@fanout.open_reader, binary: true)
    end

    attr_reader :text_window #: Window
    attr_reader :byte_window #: Window

    # Number of bytes actually retrieved from the upstream so far, including
    # bytes already discarded from the buffer.
    #: () -> Integer
    def bytes_read
      @fanout.bytes_read
    end

    # Number of bytes currently held in the shared buffer.
    #: () -> Integer
    def buffered_bytes
      @fanout.buffered_bytes
    end

    # Absolute byte range currently held in the shared buffer.
    #: () -> [Integer, Integer]
    def buffered_range
      @fanout.buffered_range
    end

    # Configured upper bound on the shared buffer, or nil when unlimited.
    #: () -> Integer?
    def max_buffer_size
      @fanout.max_buffer_size
    end

    # Number of times the upstream close path ran. The enumerator is opened
    # once, so this can only ever reach 1.
    #: () -> Integer
    def upstream_close_count
      @upstream_close_count
    end

    # Closes both windows, terminates chunk retrieval and releases the buffer.
    #: () -> void
    def close
      @fanout.close
    end

    #: () -> bool
    def closed?
      @fanout.closed?
    end

    # A reading window over the shared stream. Text windows decode whole lines,
    # byte windows return raw binary strings.
    class Window
      # @rbs @reader: StreamFanout::Reader
      # @rbs @encoding: Encoding
      # @rbs @binary: bool

      #: (StreamFanout::Reader reader, ?encoding: (String | Encoding), ?binary: boolish) -> void
      def initialize(reader, encoding: "utf-8", binary: false)
        @reader   = reader
        @binary   = !!binary
        @encoding = @binary ? Encoding::BINARY : Encoding.find(encoding)
      rescue ArgumentError
        @encoding = Encoding::BINARY
      end

      # Absolute byte position of this window in the original stream.
      #: () -> Integer
      def pos
        @reader.pos
      end
      alias tell pos

      # Reads the next line. A line is handed over only once its complete line
      # ending is available, even when separator bytes arrive in separate
      # chunks. With chomp: true the line ending is removed while the window
      # position still advances over the original bytes.
      #: (?String? separator_or_limit, ?Integer? limit, ?chomp: boolish) -> String?
      def gets(separator_or_limit = $/, limit = nil, chomp: false)
        line = @reader.gets(separator_or_limit, limit, chomp: chomp)
        return nil if line.nil?

        line.force_encoding(@encoding) unless @binary
        line
      end

      # Reads raw bytes. Text windows decode the bytes into the window
      # encoding; an explicit output buffer keeps its own encoding.
      #: (?Integer? length, ?String? outbuf) -> String?
      def read(length = nil, outbuf = nil)
        data = @reader.read(length, outbuf)
        return data if @binary || data.nil? || outbuf

        data.force_encoding(@encoding)
        data
      end

      # Reads at most the given number of bytes that are readily available.
      # A byte window may stop in the middle of a multibyte character.
      #: (?Integer? maxlen, ?String? outbuf) -> String
      def readpartial(maxlen = nil, outbuf = nil)
        @reader.readpartial(maxlen, outbuf)
      end

      # Retains the current absolute position, returning a token that keeps the
      # content buffered until it is released.
      #: () -> StreamFanout::Marker
      def retain
        @reader.retain
      end

      # Moves the window back to a retained position still present in the
      # buffer.
      #: (StreamFanout::Marker | Integer position) -> Integer
      def seek(position)
        @reader.seek(position)
      end

      #: () -> bool
      def eof?
        @reader.eof?
      end

      # Closes only this window; the upstream stream stays open while another
      # window is still using it.
      #: () -> void
      def close
        @reader.close
      end

      #: () -> bool
      def closed?
        @reader.closed?
      end
    end
  end
end
