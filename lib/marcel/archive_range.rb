# frozen_string_literal: true

module Marcel
  # Raised when an attachment's declared archive range cannot be read in full.
  #
  # The archive offset is the absolute position in the original volume where the
  # shortfall occurred; logical_offset is the position in the attachment's own
  # payload. Attachment identifies the range the failure belongs to.
  class ArchiveError < IOError
    attr_reader :attachment, :archive_offset, :logical_offset, :expected_bytes,
                :received_bytes, :part_index, :reason

    def initialize(message = nil, attachment: nil, archive_offset: nil, logical_offset: nil,
                   expected_bytes: nil, received_bytes: nil, part_index: nil, reason: nil)
      @attachment = attachment
      @archive_offset = archive_offset
      @logical_offset = logical_offset
      @expected_bytes = expected_bytes
      @received_bytes = received_bytes
      @part_index = part_index
      @reason = reason
      super(message || build_message)
    end

    # The failure's absolute position in the original archive.
    def offset
      @archive_offset
    end

    def label
      @attachment
    end

    def to_h
      {
        attachment: @attachment,
        archive_offset: @archive_offset,
        logical_offset: @logical_offset,
        expected_bytes: @expected_bytes,
        received_bytes: @received_bytes,
        part_index: @part_index,
        reason: @reason
      }
    end

    private
      def build_message
        letter = @attachment ? "attachment #{@attachment}" : "attachment"
        archive = @archive_offset ? "archive offset #{@archive_offset}" : "unknown archive offset"
        logical = @logical_offset ? ", attachment offset #{@logical_offset}" : ""
        if @reason
          "#{letter}: #{archive}#{logical}: #{@reason}"
        elsif @expected_bytes
          "#{letter}: #{archive}#{logical}: short read (wanted #{@expected_bytes} bytes, got #{@received_bytes || 0})"
        else
          "#{letter}: #{archive}#{logical}: read failed"
        end
      end
  end

  # A logical byte range assembled from pieces of an original archive.
  #
  # A single attachment is one physical run: +offset+ and +length+ are absolute
  # positions in the archive, not in the attachment. +length+ is also the attachment's
  # own size, so reads that reach it are that attachment's EOF.
  #
  # An index entry may compose several runs in logical order. A run is read from the
  # archive at its own absolute offset, so the physical runs may appear in any order
  # in the volume and may be shared by other entries. A run may also be declared a
  # sealed sparse run, for which zero bytes are supplied without allocating the run.
  # Only declared runs are read: filler between them is never sampled.
  class ArchiveRange
    Error = ArchiveError
    ReadError = ArchiveError

    Part = Struct.new(:kind, :offset, :length, :sealed, keyword_init: true) do
      def sparse?
        kind == :sparse
      end

      def physical?
        kind == :physical
      end

      def to_h
        if sparse?
          { kind: :sparse, length: length, sealed: sealed }
        else
          { kind: :physical, offset: offset, length: length }
        end
      end
    end

    # A single physical run beginning at +offset+ in the archive.
    def self.at(archive, offset:, length: nil, size: nil, name: nil, attachment: nil, label: nil)
      length ||= size
      new(archive, parts: [ { offset: offset, length: length } ],
            name: name, attachment: attachment, label: label)
    end

    # An index entry joining runs in the order given. Runs accept a hash
    # ({ offset:, length: } or { sparse:, length: }), a [offset, length] pair, or Part.
    def self.compose(archive, parts = nil, name: nil, attachment: nil, label: nil, **options)
      parts ||= options[:parts] || options[:runs] || options[:segments] || options[:ranges]
      new(archive, parts: parts, name: name, attachment: attachment,
            label: options[:label] || label)
    end

    attr_reader :archive, :parts, :label

    def initialize(archive, parts: nil, offset: nil, length: nil, size: nil,
                   name: nil, attachment: nil, label: nil, **options)
      parts ||= options[:runs] || options[:segments] || options[:ranges]
      if parts.nil? && !offset.nil?
        length ||= size || options[:bytes]
        parts = [ { offset: offset, length: length } ]
      end
      raise ArgumentError, "no archive runs given" if parts.nil? || Array(parts).empty?

      @archive = archive
      @label = attachment || label || name
      @parts = Array(parts).map { |part| normalize_part(part) }.freeze
      @starts = []
      @ends = []
      cursor = 0
      @parts.each do |part|
        @starts << cursor
        cursor += part.length
        @ends << cursor
      end
      @size = cursor
      @reader = nil
    end

    def size
      @size
    end

    alias length size

    def logical_start
      0
    end

    def logical_end
      @size
    end

    def attachment
      @label
    end

    # Absolute [offset, length] pairs of the physical archive runs this entry indexes.
    def physical_ranges
      @parts.filter_map { |part| [ part.offset, part.length ] unless part.sparse? }
    end

    def archive_ranges
      physical_ranges.map { |offset, length| offset...(offset + length) }
    end

    def sparse_ranges
      @parts.each_with_index.filter_map do |part, index|
        [ @starts[index], part.length ] if part.sparse?
      end
    end

    def receipt
      physical = physical_ranges.map { |offset, length| "#{offset}+#{length}" }.join(", ")
      sparse = sparse_ranges.map { |start, length| "#{start}+#{length}" }.join(", ")
      letter = @label ? "attachment #{@label}" : "attachment"
      text = "#{letter}: logical size #{@size}; physical archive ranges [#{physical}]"
      text += "; sealed sparse lengths [#{sparse}]" unless sparse.empty?
      text
    end

    def to_h
      {
        attachment: @label,
        logical_size: @size,
        parts: @parts.map(&:to_h),
        physical_ranges: physical_ranges,
        sparse_ranges: sparse_ranges
      }
    end

    def stream(attachment: nil)
      Stream.new(self, attachment: attachment)
    end

    def with_archive(archive)
      ArchiveRange.new(archive, parts: @parts.map { |part| part.to_h },
                       attachment: @label)
    end

    alias io stream

    # Opens a reader that begins at a logical position, for continuation after another
    # reader has consumed a prefix.
    def reader(position = 0, attachment: nil)
      stream = stream(attachment: attachment)
      stream.seek(position)
      stream
    end

    # Reads +length+ logical bytes beginning at +position+. Returns nil only when
    # +position+ is outside the logical range and data was requested; a request that
    # runs past the logical end is truncated there, so the attachment's size is its EOF.
    def read_from(position, length, attachment: nil)
      position = Integer(position)
      length = Integer(length)
      return "".b if length.zero?
      return nil if position >= @size && length.positive?
      return "".b if length <= 0
      length = [ length, @size - position ].min

      data = "".b
      cursor = position
      while data.bytesize < length
        index = part_index_at(cursor)
        part = @parts[index]
        within = cursor - @starts[index]
        take = [ length - data.bytesize, part.length - within ].min

        if part.sparse?
          data << ("\0".b * take)
        else
          data << physical_reader.read_physical(
            part.offset + within, take,
            attachment: attachment || @label, logical_offset: cursor, part_index: index
          )
        end

        cursor += take
      end

      data
    end

    def part_index_at(position)
      low = 0
      high = @parts.length - 1
      while low < high
        middle = (low + high + 1) / 2
        if @starts[middle] <= position
          low = middle
        else
          high = middle - 1
        end
      end
      low
    end

    def subrange(start, length, attachment: nil)
      position = Integer(start)
      length = Integer(length)
      raise ArgumentError, "negative subrange position" if position.negative?
      raise ArgumentError, "negative subrange length" if length.negative?

      parts = []
      finish = position + length
      @parts.each_with_index do |part, index|
        from = [ @starts[index], position ].max
        to = [ @ends[index], finish ].min
        next if to <= from

        if part.sparse?
          parts << { sparse: to - from, sealed: part.sealed }
        else
          parts << { offset: part.offset + (from - @starts[index]), length: to - from }
        end
      end
      ArchiveRange.compose(@archive, parts, attachment: attachment || @label)
    end

    private
      def physical_reader
        @physical_reader ||= Reader.new(@archive)
      end

      def normalize_part(part)
        case part
        when Part
          part
        when Array
          offset, length = part
          physical_part(offset, length)
        when Hash
          normalize_hash(part)
        else
          if part.respond_to?(:to_h)
            normalize_hash(part.to_h.transform_keys(&:to_sym))
          else
            raise ArgumentError, "unsupported archive run: #{part.inspect}"
          end
        end
      end

      def normalize_hash(part)
        kind = part[:kind]&.to_sym
        sparse = part[:sparse]
        kind ||= (sparse || part[:zeros] || part[:gap] || part[:sealed]) ? :sparse : :physical
        length = part[:length] || part[:len] || part[:bytes]
        if kind == :sparse
          declared = part[:sparse]
          length = declared if length.nil? && declared && declared != true
          raise ArgumentError, "a sparse run needs a length" if length.nil?
          Part.new(kind: :sparse, offset: nil,
                   length: integer_field(length, :length),
                   sealed: part.fetch(:sealed, true) == false ? false : true)
        elsif kind == :physical
          offset = part[:offset] || part[:start] || part[:at]
          physical_part(offset, length || part[:size])
        else
          raise ArgumentError, "unsupported archive run kind: #{kind.inspect}"
        end
      end

      public

      def physical_part(offset, length)
        Part.new(kind: :physical, offset: integer_field(offset, :offset),
                 length: integer_field(length, :length), sealed: false)
      end

      def integer_field(value, name)
        raise ArgumentError, "archive run needs an integer #{name}" if value.nil?

        integer = Integer(value)
        raise ArgumentError, "archive run #{name} must not be negative" if integer.negative?

        integer
      end

    # Read-side cursor for an attachment. Every physical read saves and restores the
    # shared archive's own read position, so callers and other attachment readers can
    # continue from where they were.
    class Reader
      def initialize(archive)
        @archive = archive
      end

      def read_physical(offset, length, attachment:, logical_offset: 0, part_index: nil)
        return "".b if length.zero?

        saved = capture_position
        data = "".b
        begin
          seek(offset)
          while data.bytesize < length
            wanted = length - data.bytesize
            chunk = read_chunk(wanted)
            if chunk.nil? || chunk.empty?
              raise failure(attachment, offset + data.bytesize, logical_offset + data.bytesize,
                            wanted, data.bytesize, part_index, "reached end of archive")
            end

            chunk = chunk.b
            chunk = chunk.byteslice(0, wanted) if chunk.bytesize > wanted
            data << chunk
          end
        rescue ArchiveError
          raise
        rescue StandardError => error
          position = physical_position || offset + data.bytesize
          raise failure(attachment, position, logical_offset + data.bytesize,
                        length - data.bytesize, data.bytesize, part_index,
                        "#{error.class}: #{error.message}")
        ensure
          restore_position(saved)
        end
        data
      end

      def read_at(offset, length, attachment: nil, logical_offset: 0)
        read_physical(offset, length, attachment: attachment, logical_offset: logical_offset)
      end

      private
        def seek(offset)
          unless @archive.respond_to?(:seek)
            raise failure(nil, offset, 0, 0, 0, nil, "archive does not support random access")
          end
          @archive.seek(offset)
        end

        def read_chunk(length)
          raise IOError, "archive does not support reads" unless @archive.respond_to?(:read)

          @archive.read(length)
        end

        def physical_position
          [ :pos, :tell, :position ].each do |method|
            next unless @archive.respond_to?(method)

            begin
              value = @archive.public_send(method)
              return value if value.is_a?(Integer)
            rescue StandardError
              next
            end
          end
          nil
        end

        alias capture_position physical_position

        def restore_position(position)
          return if position.nil? || !@archive.respond_to?(:seek)
          @archive.seek(position)
        rescue StandardError
          nil
        end

        def failure(attachment, archive_offset, logical_offset, expected, received, part_index, reason)
          ArchiveError.new(
            attachment: attachment,
            archive_offset: archive_offset,
            logical_offset: logical_offset,
            expected_bytes: expected,
            received_bytes: received,
            part_index: part_index,
            reason: reason
          )
        end
    end

    # An IO-like reader over one archive range. Position, rewind and size are measured
    # from the attachment's logical first byte; reads never move the archive's own
    # read position.
    class Stream
      attr_reader :range, :attachment

      def initialize(range, attachment: nil)
        @range = range
        @attachment = attachment || range.attachment
        @position = 0
      end

      def size
        @range.size
      end

      alias length size

      def pos
        @position
      end

      alias tell pos

      def offset
        @position
      end

      def logical_start
        0
      end

      def logical_end
        size
      end

      def seek(amount, whence = ::IO::SEEK_SET)
        amount = Integer(amount)
        target = case whence
          when ::IO::SEEK_SET then amount
          when ::IO::SEEK_CUR then @position + amount
          when ::IO::SEEK_END then size + amount
          else raise ArgumentError, "invalid whence #{whence.inspect}"
        end
        raise Errno::EINVAL, "negative seek position" if target.negative?

        @position = [ target, size ].min
        @position
      end

      def rewind
        @position = 0
        self
      end

      def eof?
        @position >= size
      end

      def read(length = nil, buffer = nil)
        if length.nil?
          data = @range.read_from(@position, size - @position, attachment: @attachment)
          data ||= "".b
        else
          length = Integer(length)
          raise ArgumentError, "negative length #{length}" if length.negative?
          if length.zero?
            data = "".b
          else
            remaining = size - @position
            return nil if remaining <= 0

            data = @range.read_from(@position, [ length, remaining ].min, attachment: @attachment)
          end
        end

        data = data.b
        @position += data.bytesize
        if buffer
          buffer.replace(data)
          data = buffer
        end
        data
      end

      def pread(length, offset)
        length = Integer(length)
        @range.read_from(Integer(offset), length, attachment: @attachment) || "".b
      end

      def physical_ranges
        @range.physical_ranges
      end

      def sparse_ranges
        @range.sparse_ranges
      end

      def parts
        @range.parts
      end

      def receipt
        @range.receipt
      end

      def to_h
        @range.to_h
      end
    end
  end

  ArchiveIO = ArchiveRange::Stream
end
