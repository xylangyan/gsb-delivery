module Archive
  class Reader < BaseArchive
    private_class_method :new

    def self.open_filename(file_name, command = nil, strip_components: 0)
      if block_given?
        reader = open_filename file_name, command, strip_components: strip_components
        begin
          yield reader
        ensure
          reader.close
        end
      else
        new file_name: file_name, command: command, strip_components: strip_components
      end
    end

    def self.open_fd(fd, command = nil, strip_components: 0)
      if block_given?
        reader = open_fd fd, command, strip_components: strip_components
        begin
          yield reader
        ensure
          reader.close
        end
      else
        new fd: fd, command: command, strip_components: strip_components
      end
    end

    def self.open_memory(string, command = nil)
      if block_given?
        reader = open_memory string, command
        begin
          yield reader
        ensure
          reader.close
        end
      else
        new memory: string, command: command
      end
    end

    def self.open_stream(reader)
      if block_given?
        reader = new reader: reader
        begin
          yield reader
        ensure
          reader.close
        end
      else
        new reader: reader
      end
    end

    attr_reader :strip_components

    def initialize(params = {})
      super C.method(:archive_read_new), C.method(:archive_read_finish)

      if params[:strip_components]
        raise ArgumentError, "Expected Integer as strip_components" unless params[:strip_components].is_a?(Integer)

        @strip_components = params[:strip_components]
      else
        @strip_components = 0
      end

      if params[:command]
        cmd = params[:command]
        raise Error, @archive if C.archive_read_support_compression_program(archive, cmd) != C::OK
      else
        raise Error, @archive if C.archive_read_support_compression_all(archive) != C::OK
      end

      raise Error, @archive if C.archive_read_support_format_all(archive) != C::OK

      case
      when params[:file_name]
        raise Error, @archive if C.archive_read_open_filename(archive, params[:file_name], 1024) != C::OK
      when params[:fd]
        raise Error, @archive if C.archive_read_open_fd(archive, params[:fd], 1024) != C::OK
      when params[:memory]
        str = params[:memory]
        @data = FFI::MemoryPointer.new(str.bytesize + 1)
        @data.write_string str, str.bytesize
        raise Error, @archive if C.archive_read_open_memory(archive, @data, str.bytesize) != C::OK
      when params[:reader]
        @reader = params[:reader]
        @buffer = nil

        @read_callback = FFI::Function.new(:int, %i{pointer pointer pointer}) do |_, _, archive_data|
          data = @reader.call || ""
          @buffer = FFI::MemoryPointer.new(:char, data.size) if @buffer.nil? || @buffer.size < data.size
          @buffer.write_bytes(data)
          archive_data.write_pointer(@buffer)
          data.size
        end
        C.archive_read_set_read_callback(archive, @read_callback)

        if @reader.respond_to?(:skip)
          @skip_callback = FFI::Function.new(:int, %i{pointer pointer int64}) do |_, _, offset|
            @reader.skip(offset)
          end
          C.archive_read_set_skip_callback(archive, @skip_callback)
        end

        if @reader.respond_to?(:seek)
          @seek_callback = FFI::Function.new(:int, %i{pointer pointer int64 int}) do |_, _, offset, whence|
            @reader.seek(offset, whence)
          end
          C.archive_read_set_seek_callback(archive, @seek_callback)
        end

        # Required or open1 will segfault, even though the callback data is not used.
        C.archive_read_set_callback_data(archive, nil)
        raise Error, @archive if C.archive_read_open1(archive) != C::OK
      end
    rescue
      close
      raise
    end

    def extract(entry, flags = 0, destination: nil)
      raise ArgumentError, "Expected Archive::Entry as first argument" unless entry.is_a? Entry
      raise ArgumentError, "Expected Integer as second argument" unless flags.is_a? Integer
      raise ArgumentError, "Expected String as destination" if destination && !destination.is_a?(String)

      if destination
        # We update the pathname here so this will change for the caller as a side effect, but this seems convenient and accurate?
        pathname = C.archive_entry_pathname(entry.entry)
        C.archive_entry_set_pathname(entry.entry, "#{destination}/#{pathname}")
      end

      flags |= EXTRACT_FFLAGS
      raise Error, @archive if C.archive_read_extract(archive, entry.entry, flags) != C::OK
    end

    def header_position
      raise Error, @archive if C.archive_read_header_position archive
    end

    def next_header(clone_entry: false)
      entry_ptr = FFI::MemoryPointer.new(:pointer)
      case C.archive_read_next_header(archive, entry_ptr)
      when C::OK
        @current_entry = Entry.from_pointer entry_ptr.read_pointer, clone: clone_entry
      when C::EOF
        @eof = true
        @current_entry = nil
        nil
      else
        raise Error, @archive
      end
    end

    #
    # The entry most recently returned by #next_header.  Delivery checks may
    # use it without advancing the reader again.
    #
    def current_entry
      @current_entry
    end

    #
    # Attach a Delivery::Ledger and the volume identifier for the stream this
    # reader walks.  Both are optional and do not alter ordinary reads.
    #
    attr_accessor :delivery_ledger, :delivery_volume

    #
    # Deliver the current member through a Delivery ledger.  This is the
    # explicit counterpart to opt-in read_data delivery.
    #
    def deliver(ledger = @delivery_ledger, volume: @delivery_volume, occurrence: nil,
                entry: nil, chunk_size: nil, raise_on_error: true,
                expected_digest: nil, **options, &block)
      raise ArgumentError, "Expected Delivery::Ledger as first argument" unless ledger.is_a?(Delivery::Ledger)
      volume ||= options[:original_volume] || options[:old_volume]
      occurrence ||= options[:member_occurrence] || options[:ord] || options[:old_occurrence]
      chunk_size ||= options[:chunk] || options[:block_size]
      expected_digest ||= options[:digest] || options[:checksum]
      raise ArgumentError, "Expected volume identifier" if volume.nil?

      if entry == :current
        entry = current_entry
      end
      entry ||= next_header
      result = ledger.consume_current(self, entry, volume: volume, occurrence: occurrence,
                                      chunk_size: chunk_size || C::DATA_BUFFER_SIZE,
                                      expected_digest: expected_digest, &block)
      raise result.error if raise_on_error && result.respond_to?(:failed?) && result.failed?

      result
    end
    alias deliver_current deliver
    alias accept deliver

    #
    # Advance to the next header and deliver it.
    #
    def deliver_next(ledger = @delivery_ledger, **options, &block)
      deliver(ledger, **options.merge(entry: nil), &block)
    end
    alias next_delivery deliver_next

    #
    # Reclaim an original occurrence from an approved mirror occurrence.
    # The real reader's header entry point positions the mirror member.
    #
    def reclaim(ledger = @delivery_ledger, reclaim = nil, volume: nil, occurrence: nil,
                mirror_volume: nil, mirror_occurrence: nil, old_volume: nil, old_occurrence: nil,
                chunk_size: nil, raise_on_error: true, expected_digest: nil, **options, &block)
      raise ArgumentError, "Expected Delivery::Ledger as first argument" unless ledger.is_a?(Delivery::Ledger)
      volume ||= options[:old_volume] || options[:original_volume]
      occurrence ||= options[:old_occurrence] || options[:member_occurrence] || options[:ord]
      mirror_volume ||= options[:source_volume] || options[:mirror]
      mirror_occurrence ||= options[:source_occurrence] || options[:mirror_ord]
      chunk_size ||= options[:chunk] || options[:block_size]

      result = ledger.reclaim(self, reclaim, volume: volume, occurrence: occurrence,
                              mirror_volume: mirror_volume, mirror_occurrence: mirror_occurrence,
                              old_volume: old_volume, old_occurrence: old_occurrence,
                              chunk_size: chunk_size || C::DATA_BUFFER_SIZE,
                              expected_digest: expected_digest, &block)
      raise result.error if raise_on_error && result.respond_to?(:failed?) && result.failed?

      result
    end

    def each_entry
      while (entry = next_header)
        next if strip_entry_components!(entry).nil?

        yield entry
      end
    end

    def each_entry_with_data(_size = C::DATA_BUFFER_SIZE)
      while (entry = next_header)
        next if strip_entry_components!(entry).nil?

        yield entry, read_data
      end
    end

    #
    # Read the current member's data.
    #
    # Ordinary behavior is unchanged: without a block it returns all bytes as
    # a String (or the byte count for an empty member); with a block it yields
    # chunks and returns the byte count.
    #
    # When delivery acceptance is requested, the member is handled by
    # Delivery::CheckedRead in caller-sized chunks and the result is a
    # Delivery::Receipt or a Delivery::Rejected.  Delivery-only errors do
    # not change the legacy path.
    #
    def read_data(size = C::DATA_BUFFER_SIZE, entry: :current, delivery: nil,
                  volume: @delivery_volume, occurrence: nil, ledger: @delivery_ledger,
                  raise_on_error: false, expected_digest: nil, &block)
      raise ArgumentError, "Buffer size must be > 0 (was: #{size})" unless size.is_a?(Integer) && size > 0

      if delivery
        ledger ||= Delivery::Ledger.new
        entry = current_entry if entry == :current
        entry ||= next_header
        result = ledger.consume_current(self, entry, volume: volume, occurrence: occurrence,
                                        chunk_size: size, expected_digest: expected_digest, &block)
        raise result.error if raise_on_error && result.respond_to?(:failed?) && result.failed?

        return result
      end

      data = nil

      buffer = FFI::MemoryPointer.new(size)
      len = 0
      while (n = C.archive_read_data(archive, buffer, size)) > 0
        case n
        when C::FATAL, C::WARN, C::RETRY
          raise Error, @archive
        else
          if block_given?
            yield buffer.get_bytes(0, n)
          else
            data ||= +""
            data.concat(buffer.get_bytes(0, n))
          end
        end
        len += n
      end

      data || len
    end

    def save_data(file_name)
      IO.sysopen(file_name, "wb") do |fd|
        raise Error, @archive if C.archive_read_data_into_fd(archive, fd) != C::OK
      end
    end

    private

    #
    # See:
    #   1. https://github.com/libarchive/libarchive/blob/6a9dcf9fc429e2dc9fb08e669bf7b0bed4d5edf9/tar/read.c#L346
    #   2. https://github.com/libarchive/libarchive/blob/a11f15860ae39ecdc8173243a211cdafc8ac893c/tar/util.c#L523-L535
    #   3. https://github.com/libarchive/libarchive/blob/a11f15860ae39ecdc8173243a211cdafc8ac893c/tar/util.c#L554-L560
    #
    # @param entry [Archive::Entry]
    #
    # @return [Archive::Entry, nil] entry stripped or nil if entry is no longer relevant due to stripping
    #
    def strip_entry_components!(entry)
      if strip_components > 0
        name = entry.pathname
        original_name = name.dup
        hardlink_name = entry.hardlink
        original_hardlink_name = hardlink_name.dup

        strip_path_components!(name)
        return if name.empty?

        unless hardlink_name.nil?
          strip_path_components!(hardlink_name)
          return if hardlink_name.empty?
        end

        if name != original_name
          entry.copy_pathname(name)
        end
        entry.copy_hardlink(hardlink_name) if hardlink_name != original_hardlink_name
      end

      entry
    end

    #
    # @param path [String]
    #
    # @return [String]
    #
    def strip_path_components!(path)
      if strip_components > 0
        is_dir = path.end_with?("/")
        updated_path = path.split("/").drop(strip_components).join("/")
        updated_path = is_dir && updated_path != "" ? updated_path + "/" : updated_path
        path.gsub!(path, updated_path)
      else
        path
      end
    end
  end
end
