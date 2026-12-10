# frozen_string_literal: true

require_relative 'period'
require_relative 'receipt_store'

class Logger
  # Device used for logging messages.
  class LogDevice
    include Period

    attr_reader :dev
    attr_reader :filename
    attr_reader :receipts
    include MonitorMixin

    def initialize(
      log = nil, shift_age: nil, shift_size: nil, shift_period_suffix: nil,
      binmode: false, reraise_write_errors: [], skip_header: false,
      receipt_dir: nil, writer_code: nil
    )
      @dev = @filename = @shift_age = @shift_size = @shift_period_suffix = nil
      @binmode = binmode
      @reraise_write_errors = reraise_write_errors
      @skip_header = skip_header
      @line_no = 0
      @line_seq = 0
      @write_no = 0
      @inherited_pending = []
      mon_initialize
      set_dev(log)
      set_file(shift_age, shift_size, shift_period_suffix) if @filename
      if receipt_dir && @filename
        @receipts = ReceiptStore.new(receipt_dir, writer: writer_code || WriterIdentity.generate)
        record_open
      end
    end

    def write(message)
      handle_write_errors("writing") do
        synchronize do
          if @shift_age and @dev.respond_to?(:stat)
            handle_write_errors("shifting") {check_shift_log}
          end
          if @receipts && @filename
            durable_write(message.to_s)
          else
            handle_write_errors("writing") {@dev.write(message)}
          end
        end
      end
    end

    def close
      begin
        synchronize do
          @dev.close rescue nil
        end
      rescue Exception
        @dev.close rescue nil
      end
    end

    def reopen(log = nil, shift_age: nil, shift_size: nil, shift_period_suffix: nil, binmode: nil)
      # reopen the same filename if no argument, do nothing for IO
      log ||= @filename if @filename
      @binmode = binmode unless binmode.nil?
      if log
        synchronize do
          if @filename and @dev
            @dev.close rescue nil # close only file opened by Logger
            @filename = nil
          end
          set_dev(log)
          set_file(shift_age, shift_size, shift_period_suffix) if @filename
          if @receipts && @filename
            record_open
            handle_write_errors("writing") { drain_queue }
          end
        end
      end
      self
    end

  private

    # :stopdoc:

    MODE = File::WRONLY | File::APPEND
    # TruffleRuby < 24.2 does not have File::SHARE_DELETE
    if File.const_defined? :SHARE_DELETE
      MODE_TO_OPEN = MODE | File::SHARE_DELETE | File::BINARY
    else
      MODE_TO_OPEN = MODE | File::BINARY
    end
    MODE_TO_CREATE = MODE_TO_OPEN | File::CREAT | File::EXCL

    def set_dev(log)
      if log.respond_to?(:write) and log.respond_to?(:close)
        @dev = log
        if log.respond_to?(:path) and path = log.path
          if File.exist?(path)
            @filename = path
          end
        end
      else
        @dev = open_logfile(log)
        @filename = log
      end
    end

    def set_file(shift_age, shift_size, shift_period_suffix)
      @shift_age = shift_age || @shift_age || 7
      @shift_size = shift_size || @shift_size || 1048576
      @shift_period_suffix = shift_period_suffix || @shift_period_suffix || '%Y%m%d'

      unless @shift_age.is_a?(Integer)
        base_time = @dev.respond_to?(:stat) ? @dev.stat.mtime : Time.now
        @next_rotate_time = next_rotate_time(base_time, @shift_age)
      end
    end

    if MODE_TO_OPEN == MODE
      def fixup_mode(dev)
        dev
      end
    else
      def fixup_mode(dev)
        return dev if @binmode
        dev.autoclose = false
        old_dev = dev
        dev = File.new(dev.fileno, mode: MODE, path: dev.path)
        old_dev.close
        PathAttr.set_path(dev, filename) if defined?(PathAttr)
        dev
      end
    end

    def open_logfile(filename)
      begin
        dev = File.open(filename, MODE_TO_OPEN)
      rescue Errno::ENOENT
        create_logfile(filename)
      else
        dev = fixup_mode(dev)
        dev.sync = true
        dev.binmode if @binmode
        dev
      end
    end

    def create_logfile(filename)
      begin
        logdev = File.open(filename, MODE_TO_CREATE)
        logdev.flock(File::LOCK_EX)
        logdev = fixup_mode(logdev)
        logdev.sync = true
        logdev.binmode if @binmode
        add_log_header(logdev) unless @skip_header
        logdev.flock(File::LOCK_UN)
        logdev
      rescue Errno::EEXIST
        # file is created by another process
        open_logfile(filename)
      end
    end

    def handle_write_errors(mesg)
      yield
    rescue *@reraise_write_errors
      raise
    rescue
      warn("log #{mesg} failed. #{$!}")
    end

    def current_inode
      @dev.stat.ino
    rescue SystemCallError
      nil
    end

    # Record opening a physical file and remember any still-pending bytes a
    # previous endpoint left on this path.  Those receipts block this
    # endpoint until settled; receipts created later by other live endpoints
    # do not.
    def record_open
      @receipts.opened(@filename, inode: current_inode)
      @inherited_pending = @receipts.inherited_pending_ids(@filename, inode: current_inode)
    end

    def path_blocked?
      @inherited_pending = @receipts.prune_pending(@inherited_pending)
      @receipts.path_blocked?(@filename, @inherited_pending)
    end

    # Split an accepted message into whole-line fragments while keeping a
    # multibyte character attached to the fragment that starts it, so a
    # rotation can never leave half a character on either side.
    def each_fragment(message)
      return enum_for(__method__, message) unless block_given?
      bytes = message.b
      return if bytes.empty?
      source_encoding = message.encoding
      pos = 0
      line_no = @line_no
      line_seq = @line_seq
      while pos < bytes.bytesize
        nl = bytes.index("\n", pos) || bytes.bytesize
        fragment = bytes.byteslice(pos, nl - pos)
        fragment << bytes.byteslice(nl, 1) if nl < bytes.bytesize
        yield fragment.dup, line_no, line_seq, source_encoding
        pos = nl + (nl < bytes.bytesize ? 1 : 0)
        if nl < bytes.bytesize
          line_no += 1
          line_seq = 0
        else
          line_seq += 1
        end
      end
      @line_no = line_no
      @line_seq = line_seq
    end

    def encoding_profile(bytes, source_encoding)
      probe = bytes.dup.force_encoding(source_encoding)
      valid = probe.valid_encoding?
      partial = !valid && trailing_partial_multibyte?(probe)
      [source_encoding.name, valid, partial]
    end

    # A fragment ends in the middle of a multibyte character when its final
    # bytes form an incomplete code point rather than a complete invalid
    # byte.  Encoding raises InvalidByteSequenceError which records the
    # distinction directly.
    def trailing_partial_multibyte?(string)
      begin
        string.encode(Encoding::UTF_16LE)
      rescue Encoding::InvalidByteSequenceError => error
        return error.incomplete_input?
      rescue EncodingError
        return false
      end
      false
    end

    def durable_write(message)
      # Flush anything held from an earlier, blocked call first, so bytes
      # reach the file in the same order they were received.
      drain_queue
      each_fragment(message) do |fragment, line_no, line_seq, source_encoding|
        @write_no += 1
        encoding, valid, partial = encoding_profile(fragment, source_encoding)
        if path_blocked?
          enqueue_fragment(fragment, line_no, line_seq, encoding, valid, partial)
          next
        end
        write_with_receipt(fragment, line_no, line_seq, encoding, valid, partial)
      end
      drain_queue
    end

    def enqueue_fragment(fragment, line_no, line_seq, encoding, valid, partial)
      @receipts.register_pending(
        path: @filename, inode: current_inode, offset: -1, bytes: fragment,
        line_no: line_no, line_seq: line_seq, write_no: @write_no,
        encoding: encoding, valid_encoding: valid,
        partial_multibyte: partial, state: "queued"
      )
    end

    def write_with_receipt(fragment, line_no, line_seq, encoding, valid, partial,
                           receipt_id: nil)
      offset = @dev.stat.size
      receipt_id ||= @receipts.register_pending(
        path: @filename, inode: current_inode, offset: offset, bytes: fragment,
        line_no: line_no, line_seq: line_seq, write_no: @write_no,
        encoding: encoding, valid_encoding: valid,
        partial_multibyte: partial
      )
      begin
        written = @dev.write(fragment)
        @dev.flush
        @dev.fsync rescue nil
        actual_size = @dev.stat.size
        if written == fragment.bytesize && actual_size >= offset + fragment.bytesize
          @receipts.confirm(receipt_id, fsync_offset: actual_size)
        else
          short = [actual_size - offset, 0].max
          @receipts.error!(receipt_id, position: short,
                           message: "short write: #{short}/#{fragment.bytesize} bytes landed")
        end
      rescue SystemCallError, IOError => error
        landed = begin
                   @dev.stat.size - offset
                 rescue SystemCallError
                   0
                 end
        @receipts.error!(receipt_id, position: [landed, 0].max, message: error.message)
        raise
      end
    end

    def drain_queue
      return unless @receipts
      until (queued = @receipts.queued_records).empty?
        break if path_blocked?
        record = queued.first
        bytes = @receipts.read_bytes(record)
        offset = @dev.stat.size
        @receipts.dispatch(record.id, path: @filename, inode: current_inode,
                           offset: offset, generation: @receipts.generation)
        write_with_receipt(
          bytes, record.line_no, record.line_seq,
          record.encoding, record.valid_encoding, record.partial_multibyte,
          receipt_id: record.id
        )
      end
    end

    def add_log_header(file)
      file.write(
        "# Logfile created on %s by %s\n" % [Time.now.to_s, Logger::ProgName]
      ) if file.size == 0
    end

    def check_shift_log
      if @shift_age.is_a?(Integer)
        # Note: always returns false if '0'.
        if @filename && (@shift_age > 0) && (@dev.stat.size > @shift_size)
          lock_shift_log { shift_log_age }
        end
      else
        now = Time.now
        if now >= @next_rotate_time
          @next_rotate_time = next_rotate_time(now, @shift_age)
          lock_shift_log { shift_log_period(previous_period_end(now, @shift_age)) }
        end
      end
    end

    def lock_shift_log
      retry_limit = 8
      retry_sleep = 0.1
      begin
        File.open(@filename, MODE_TO_OPEN) do |lock|
          lock.flock(File::LOCK_EX) # inter-process locking. will be unlocked at closing file
          if File.identical?(@filename, lock) and File.identical?(lock, @dev)
            yield # log shifting
          else
            # log shifted by another process (i-node before locking and i-node after locking are different)
            @dev.close rescue nil
            @dev = open_logfile(@filename)
            if @receipts
              record_open
              drain_queue
            end
          end
        end
        true
      rescue Errno::ENOENT
        # @filename file would not exist right after #rename and before #create_logfile
        if retry_limit <= 0
          warn("log rotation inter-process lock failed. #{$!}")
        else
          sleep retry_sleep
          retry_limit -= 1
          retry_sleep *= 2
          retry
        end
      end
    rescue
      warn("log rotation inter-process lock failed. #{$!}")
    end

    def shift_log_age
      (@shift_age-3).downto(0) do |i|
        if FileTest.exist?("#{@filename}.#{i}")
          File.rename("#{@filename}.#{i}", "#{@filename}.#{i+1}")
        end
      end
      shift_log_file("#{@filename}.0")
    end

    def shift_log_period(period_end)
      suffix = period_end.strftime(@shift_period_suffix)
      age_file = "#{@filename}.#{suffix}"
      if FileTest.exist?(age_file)
        # try to avoid filename crash caused by Timestamp change.
        idx = 0
        # .99 can be overridden; avoid too much file search with 'loop do'
        while idx < 100
          idx += 1
          age_file = "#{@filename}.#{suffix}.#{idx}"
          break unless FileTest.exist?(age_file)
        end
      end
      shift_log_file(age_file)
    end

    def shift_log_file(shifted)
      stat = @dev.stat
      old_inode = stat.ino
      @dev.close rescue nil
      File.rename(@filename, shifted)
      if @receipts
        @receipts.rotated(path: @filename, inode: old_inode,
                          shifted: shifted, generation: @receipts.generation)
      end
      @dev = create_logfile(@filename)
      record_open if @receipts
      mode, uid, gid = stat.mode, stat.uid, stat.gid
      begin
        @dev.chmod(mode) if mode
        mode = nil
        @dev.chown(uid, gid)
      rescue Errno::EPERM
        if mode
          # failed to chmod, probably nothing can do more.
        elsif uid
          uid = nil
          retry # to change gid only
        end
      end
      drain_queue if @receipts
      return true
    end
  end
end

File.open(__FILE__) do |f|
  File.new(f.fileno, autoclose: false, path: "").path
rescue IOError
  module PathAttr               # :nodoc:
    attr_reader :path

    def self.set_path(file, path)
      file.extend(self).instance_variable_set(:@path, path)
    end
  end
end
