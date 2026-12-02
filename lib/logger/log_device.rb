# frozen_string_literal: true

require 'pathname'
require_relative 'period'
require_relative 'event_index'

class Logger
  # Device used for logging messages.
  class LogDevice
    include Period

    attr_reader :dev
    attr_reader :filename
    attr_reader :event_index
    include MonitorMixin

    def initialize(
      log = nil, shift_age: nil, shift_size: nil, shift_period_suffix: nil,
      binmode: false, reraise_write_errors: [], skip_header: false,
      event_index: nil, event_index_path: nil, clocks: nil, event_clocks: nil,
      index: nil, index_path: nil, clock_registry: nil,
      business_clocks: nil, occurrence_index: nil
    )
      @dev = @filename = @shift_age = @shift_size = @shift_period_suffix = nil
      @binmode = binmode
      @reraise_write_errors = reraise_write_errors
      @skip_header = skip_header
      @event_index = nil
      @event_index_source = event_index || event_index_path ||
        index || index_path || occurrence_index
      @event_index_disabled = @event_index_source == false
      @event_clocks = clocks || event_clocks || clock_registry || business_clocks
      @volume_id = nil
      @volume_line_count = 0
      mon_initialize
      set_dev(log)
      set_file(shift_age, shift_size, shift_period_suffix) if @filename
      @event_index = build_event_index(@event_index_source, @event_clocks,
                                      default: @event_index_source == true) unless @event_index_disabled
      reset_volume_tracking if @filename
    end

    def write(message)
      write_with_event(message)
    end

    # Writes +message+ and records its position in the optional event index.
    #
    # Rotation still follows the receipt clock and the configured size, so a
    # business time that differs from the receipt time never reopens a sealed
    # volume.  +occurred_at+/+occurred_on+ are optional and are not defaulted
    # to the receipt time.
    def write_event(message, occurred_at: nil, occurred_on: nil,
                    occurrence_date: nil, event_time: nil, event_date: nil,
                    clock: nil, at: Time.now)
      date_value = occurred_on || occurrence_date || event_date
      time_value = occurred_at || event_time
      write_with_event(
        message,
        occurred_at: time_value,
        occurred_on: date_value,
        clock: clock,
        at: at,
        event: true
      )
    end
    alias write_entry write_event

    # Convenience lookups that delegate to the optional event index.
    def by_volume(volume)
      @event_index&.by_volume(volume)
    end
    alias entries_by_volume by_volume
    alias volume_entries by_volume
    alias entries_for_volume by_volume
    alias find_by_volume by_volume

    def by_occurrence_date(date)
      @event_index&.by_occurrence_date(date)
    end
    alias by_date by_occurrence_date
    alias by_event_date by_occurrence_date
    alias entries_by_occurrence_date by_occurrence_date
    alias entries_on by_occurrence_date
    alias find_by_occurrence_date by_occurrence_date

    def event_entries
      @event_index&.entries
    end
    alias occurrence_entries event_entries
    alias entries event_entries
    alias all_entries event_entries

    def event_report
      @event_index&.report
    end
    alias occurrence_report event_report
    alias receipt_report event_report
    alias delivery_report event_report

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
          reset_volume_tracking if @filename
        end
      end
      self
    end

  private

    # :stopdoc:

    def write_with_event(message, occurred_at: nil, occurred_on: nil,
                         clock: nil, at: Time.now, event: false)
      handle_write_errors("writing") do
        synchronize do
          if @shift_age and @dev.respond_to?(:stat)
            handle_write_errors("shifting") {check_shift_log}
          end
          record = event || occurred_at || occurred_on || clock
          ensure_event_index if record
          record &&= @event_index
          locked = false
          begin
            if record && @filename && @dev.respond_to?(:flock)
              @dev.flock(File::LOCK_EX)
              locked = true
            end
            if record
              ensure_event_volume if @filename
              @volume_id ||= current_volume_id
              @event_index.refresh
              line = [@volume_line_count, @event_index.last_line(@volume_id)].max + 1
              byte_offset = @dev.respond_to?(:stat) ? @dev.stat.size : 0
            end
            handle_write_errors("writing") {@dev.write(message)}
            @volume_line_count = line if record
            if record
              @event_index.record(
                volume_id: @volume_id,
                volume: @filename,
                line: line,
                byte_offset: byte_offset,
                occurred_at: occurred_at,
                occurred_on: occurred_on,
                clock: clock,
                at: at
              )
            end
          ensure
            @dev.flock(File::LOCK_UN) if locked
          end
        end
      end
    end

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

    def register_clock(name)
      @event_clocks = normalize_clock_registry(@event_clocks)
      @event_index&.register_clock(name)
      @event_clocks[name.to_s] = true
      self
    end
    alias add_clock register_clock

    def clocks
      ensure_event_index
      @event_index ? @event_index.clocks : @event_clocks
    end

    def normalize_clock_registry(clocks)
      case clocks
      when nil then {}
      when Hash then clocks.each_with_object({}) { |(k, v), h| h[k.to_s] = v }
      when Array then clocks.each_with_object({}) { |k, h| h[k.to_s] = true }
      else clocks
      end
    end

    def build_event_index(source, clocks, default: false)
      if source.is_a?(EventIndex)
        source
      elsif source.is_a?(String) || source.is_a?(Pathname)
        EventIndex.new(source, clocks: clocks)
      elsif (source || default) && @filename
        EventIndex.new("#{@filename}.events.jsonl", clocks: clocks)
      end
    end

    def ensure_event_index
      return if @event_index || @event_index_disabled
      return unless @filename || @event_index_source.is_a?(String) || @event_index_source.is_a?(Pathname)
      @event_index = build_event_index(@event_index_source, @event_clocks, default: true)
    end

    def reset_volume_tracking
      @volume_id = current_volume_id
      @volume_line_count = count_existing_lines
      @event_index&.open_volume(@volume_id, @filename) if @volume_id
    end

    def ensure_event_volume
      return unless @filename
      reset_volume_tracking if @volume_id.nil?
    end

    def current_volume_id
      stat = @dev.respond_to?(:stat) ? @dev.stat : nil
      return nil unless stat
      "#{stat.dev}:#{stat.ino}"
    rescue StandardError
      nil
    end

    def count_existing_lines
      return 0 unless @filename && File.file?(@filename)
      count = 0
      File.foreach(@filename) { count += 1 }
      count
    rescue SystemCallError, IOError
      0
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
            reset_volume_tracking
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
      sealed_volume_id = @volume_id
      @dev.close rescue nil
      File.rename(@filename, shifted)
      if sealed_volume_id
        @event_index&.seal_volume(sealed_volume_id, shifted)
      end
      @dev = create_logfile(@filename)
      reset_volume_tracking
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
