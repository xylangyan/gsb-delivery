# frozen_string_literal: true

require 'date'
require 'fileutils'
require 'json'
require 'monitor'
require 'time'

class Logger
  # Optional sidecar index for entries whose business (occurrence) time differs
  # from the time at which the log received them.
  #
  # The log itself keeps the existing receipt-time/size rotation.  This index
  # only records where an accepted entry landed: its physical volume identity,
  # line number, byte offset, receipt order, and the optional occurrence time.
  # Sealed log files are never reopened or rewritten to add a late entry.
  class EventIndex
    include MonitorMixin

    # One indexed entry.
    class Entry
      attr_reader :sequence, :volume_id, :volume, :line, :byte_offset,
                  :occurred_at, :occurred_on, :clock, :date_status,
                  :received_at

      def initialize(sequence:, volume_id:, volume:, line:, byte_offset:,
                     occurred_at: nil, occurred_on: nil, clock: nil,
                     date_status: nil, received_at: nil)
        @sequence = sequence
        @volume_id = volume_id
        @volume = volume
        @line = line
        @byte_offset = byte_offset
        @occurred_at = occurred_at
        @occurred_on = occurred_on
        @clock = clock
        @date_status = date_status || (@occurred_on ? :recorded : :unregistered)
        @received_at = received_at
      end

      alias seq sequence
      alias receipt_sequence sequence
      alias receipt_order sequence
      alias receipt_seq sequence
      alias receipt_index sequence
      alias offset byte_offset
      alias line_number line
      alias original_line line
      alias source_line line
      alias volume_name volume
      alias volume_path volume
      alias file volume
      alias occurred_date occurred_on
      alias event_date occurred_on
      alias occurrence_date occurred_on
      alias measurement_date occurred_on
      alias measured_on occurred_on
      alias business_date occurred_on
      alias business_time occurred_at
      alias measured_at occurred_at

      def recorded_date?
        @date_status == :recorded
      end
      alias has_occurrence_date? recorded_date?
      alias dated? recorded_date?

      def unregistered_date?
        @date_status == :unregistered
      end
      alias missing_date? unregistered_date?
      alias undated? unregistered_date?

      def to_h
        {
          sequence: @sequence,
          receipt_sequence: @sequence,
          receipt_order: @sequence,
          volume_id: @volume_id,
          volume: @volume,
          volume_name: @volume,
          line: @line,
          line_number: @line,
          original_line: @line,
          byte_offset: @byte_offset,
          offset: @byte_offset,
          occurred_at: @occurred_at,
          occurred_on: @occurred_on,
          occurrence_date: @occurred_on,
          measurement_date: @occurred_on,
          business_date: @occurred_on,
          clock: @clock,
          date_status: @date_status,
          received_at: @received_at
        }
      end
      alias to_hash to_h

      def [](key)
        to_h[key.to_sym]
      end
    end

    attr_reader :path
    attr_reader :clocks

    def initialize(path = nil, clocks: nil)
      mon_initialize
      @path = path && path.to_s
      @clocks = normalize_clocks(clocks)
      @sequence = 0
      @entries = []
      @volumes = {}
      @latest_volume_at_path = {}
      @journal_offset = 0
      load_journal if @path && File.file?(@path)
    end

    # Adds a business clock to the registered set.
    def register_clock(name)
      synchronize do
        if @clocks.is_a?(Hash)
          @clocks[name.to_s] = true
        elsif @clocks.is_a?(Array)
          @clocks << name.to_s
        else
          @clocks = normalize_clocks(@clocks)
          @clocks[name.to_s] = true
        end
      end
      self
    end
    alias add_clock register_clock

    # Registers a physical volume.  +volume_id+ should stay stable across a
    # rename (for example "dev:ino").
    def open_volume(volume_id, path, at: Time.now)
      volume_id = volume_id.to_s
      path = path.to_s
      synchronize do
        info = (@volumes[volume_id] ||= {})
        return self if info[:path] == path
        append(type: 'volume_open', volume_id: volume_id, path: path,
               at: format_time(at))
      end
      self
    end
    alias register_volume open_volume
    alias volume_open open_volume

    # Records the name a volume had when the logger rotated it.
    def seal_volume(volume_id, path, at: Time.now)
      append(type: 'volume_seal', volume_id: volume_id.to_s, path: path.to_s,
             at: format_time(at))
      self
    end
    alias close_volume seal_volume
    alias volume_seal seal_volume

    # Adds an accepted entry.
    #
    # +occurred_at+ may be a Time, DateTime, Date, or a parseable string.
    # +occurred_on+ may be used when only an occurrence date is known.
    # +clock+ names the business clock.  An absent occurrence time, or a
    # clock that is not registered, is reported as unregistered: the receipt
    # time is never substituted for a measurement date.
    def record(volume_id:, volume:, line:, byte_offset:, occurred_at: nil,
               occurred_on: nil, clock: nil, at: Time.now)
      occurred_time, occurred_date, status, clock = normalize_occurrence(
        occurred_at, occurred_on, clock
      )
      synchronize do
        data = {
          type: 'entry',
          sequence: nil,
          volume_id: volume_id.to_s,
          volume: volume.to_s,
          line: Integer(line),
          byte_offset: Integer(byte_offset),
          occurred_at: occurred_time,
          occurred_on: occurred_date,
          clock: clock,
          date_status: status.to_s,
          received_at: format_time(at)
        }
        append(data)
        Entry.new(
          sequence: data[:sequence],
          volume_id: data[:volume_id],
          volume: effective_volume_path(data[:volume_id], data[:volume]),
          line: data[:line],
          byte_offset: data[:byte_offset],
          occurred_at: data[:occurred_at],
          occurred_on: data[:occurred_on],
          clock: data[:clock],
          date_status: status,
          received_at: data[:received_at]
        )
      end
    end
    alias append_entry record
    alias add_entry record

    # Every indexed entry, including entries whose date is unregistered.
    def entries
      synchronize { @entries.map { |entry| materialize(entry) } }.freeze
    end
    alias all_entries entries

    # Entries written to +volume+.  +volume+ may be a volume identifier, the
    # currently open filename, or the name a sealed volume received.
    def by_volume(volume)
      key = volume.to_s
      wanted = volume_ids_for(key)
      synchronize do
        @entries.select { |entry|
          wanted.include?(entry[:volume_id]) ||
            effective_volume_path(entry[:volume_id], entry[:volume]).to_s == key
        }.map { |entry| materialize(entry) }.freeze
      end
    end
    alias entries_by_volume by_volume
    alias volume_entries by_volume
    alias entries_for_volume by_volume
    alias entry_by_volume by_volume
    alias find_by_volume by_volume
    alias find_volume by_volume
    alias for_volume by_volume
    alias volume_find by_volume

    # Entries whose recorded occurrence date is +date+.  Unregistered entries
    # are never returned here.
    def by_occurrence_date(date)
      wanted = normalize_date(date)
      return [].freeze if wanted.nil?
      synchronize do
        @entries.select { |entry| entry[:occurred_on] == wanted }.
          map { |entry| materialize(entry) }.freeze
      end
    end
    alias by_date by_occurrence_date
    alias by_event_date by_occurrence_date
    alias by_occurred_on by_occurrence_date
    alias by_business_date by_occurrence_date
    alias by_measurement_date by_occurrence_date
    alias entries_by_occurrence_date by_occurrence_date
    alias entries_by_date by_occurrence_date
    alias entries_by_event_date by_occurrence_date
    alias entries_on by_occurrence_date
    alias find_by_occurrence_date by_occurrence_date
    alias find_by_date by_occurrence_date
    alias for_occurrence_date by_occurrence_date

    # A combined lookup.  With no filters all entries are returned.
    def lookup(volume: nil, occurrence_date: nil, occurred_on: nil,
               date: nil, clock: nil, sequence: nil)
      day = occurrence_date || occurred_on || date
      list = volume ? by_volume(volume) : entries
      list = list.select { |entry| entry.occurred_on == normalize_date(day) } if day
      list = list.select { |entry| entry.clock == clock.to_s } if clock
      list = list.select { |entry| entry.sequence == sequence.to_i } if sequence
      list
    end

    def by_sequence(sequence)
      wanted = sequence.to_i
      synchronize do
        @entries.select { |entry| entry[:sequence].to_i == wanted }.
          map { |entry| materialize(entry) }.freeze
      end
    end
    alias find_by_sequence by_sequence
    alias entry_by_sequence by_sequence

    def by_volume_id(volume_id)
      key = volume_id.to_s
      synchronize do
        @entries.select { |entry| entry[:volume_id] == key }.
          map { |entry| materialize(entry) }.freeze
      end
    end
    alias entries_for_volume_id by_volume_id
    alias find_by_volume_id by_volume_id

    def volume_id_for(path)
      synchronize { volume_ids_for(path.to_s).first }
    end

    def registered
      entries.select(&:recorded_date?)
    end
    alias dated_entries registered

    def unregistered
      entries.select(&:unregistered_date?)
    end
    alias undated_entries unregistered
    alias missing_date_entries unregistered

    # A self-contained report.  Entries with no registered occurrence date are
    # kept under +unregistered+ instead of being assigned a receipt date.
    def report
      all = entries
      registered_entries = all.select(&:recorded_date?)
      unregistered_entries = all.select(&:unregistered_date?)
      by_date = {}
      registered_entries.each do |entry|
        (by_date[entry.occurred_on] ||= []) << entry
      end
      by_volume_report = {}
      all.each do |entry|
        (by_volume_report[entry.volume] ||= []) << entry
      end
      {
        entries: all.map(&:to_h),
        by_volume: by_volume_report.each_with_object({}) { |(key, value), hash|
          hash[key] = value.map(&:to_h)
        },
        by_occurrence_date: by_date.each_with_object({}) { |(key, value), hash|
          hash[key] = value.map(&:to_h)
        },
        registered: registered_entries.map(&:to_h),
        unregistered: unregistered_entries.map(&:to_h)
      }
    end
    alias delivery_report report
    alias event_report report
    alias occurrence_report report
    alias receipt_report report
    alias index_report report
    alias to_h report
    alias to_hash report

    def next_sequence
      synchronize { @sequence + 1 }
    end

    # Reloads any entries appended by other processes.
    def refresh
      synchronize do
        return self unless @path && File.file?(@path)
        File.open(@path, File::RDONLY) do |file|
          file.flock(File::LOCK_SH)
          sync_from_disk(file)
          file.flock(File::LOCK_UN)
        end
      end
      self
    end

    # Last recorded line in +volume_id+, or 0 when none is indexed yet.
    def last_line(volume_id)
      key = volume_id.to_s
      synchronize do
        @entries.reverse_each do |entry|
          return entry[:line] if entry[:volume_id] == key
        end
        0
      end
    end


    def volume_path(volume_id)
      synchronize { effective_volume_path(volume_id.to_s, nil) }
    end

    def clock_registered?(clock)
      return false if clock.nil?
      name = clock.to_s
      synchronize do
        case @clocks
        when Hash
          @clocks.key?(name) || @clocks.key?(name.to_sym)
        when Array
          @clocks.any? { |item| item.to_s == name }
        else
          if @clocks.respond_to?(:registered?)
            @clocks.registered?(clock) || @clocks.registered?(name) ||
              @clocks.registered?(name.to_sym)
          elsif @clocks.respond_to?(:include?)
            @clocks.include?(clock) || @clocks.include?(name) ||
              @clocks.include?(name.to_sym)
          else
            false
          end
        end
      end
    end

    private

    def normalize_clocks(clocks)
      case clocks
      when nil
        {}
      when Hash
        clocks.each_with_object({}) { |(key, value), hash|
          hash[key.to_s] = value
        }
      when Array
        clocks.each_with_object({}) { |key, hash| hash[key.to_s] = true }
      else
        clocks
      end
    end

    def normalize_occurrence(occurred_at, occurred_on, clock)
      clock = clock.to_s unless clock.nil?

      if occurred_at.nil? && !occurred_on.nil?
        date = normalize_date(occurred_on)
        return [nil, date, date ? :recorded : :unregistered, clock]
      end

      return [nil, nil, :unregistered, clock] if occurred_at.nil?

      if clock && !clock_registered?(clock)
        return [nil, nil, :unregistered, clock]
      end

      time, date = normalize_time_and_date(occurred_at)
      if date.nil?
        [nil, nil, :unregistered, clock]
      else
        [time && format_time(time), date, :recorded, clock]
      end
    end

    def normalize_time_and_date(value)
      case value
      when Time
        [value, value.strftime('%Y-%m-%d')]
      when DateTime
        [value.to_time, value.strftime('%Y-%m-%d')]
      when Date
        [nil, value.strftime('%Y-%m-%d')]
      when String
        parse_string_time(value)
      else
        if value.respond_to?(:to_time)
          time = value.to_time
          [time, time.strftime('%Y-%m-%d')]
        elsif value.respond_to?(:strftime)
          [nil, value.strftime('%Y-%m-%d')]
        else
          [nil, nil]
        end
      end
    end

    def parse_string_time(value)
      stripped = value.strip
      return [nil, nil] if stripped.empty?
      begin
        time = Time.parse(stripped)
        [time, time.strftime('%Y-%m-%d')]
      rescue ArgumentError
        begin
          date = Date.parse(stripped)
          [nil, date.strftime('%Y-%m-%d')]
        rescue ArgumentError
          [nil, nil]
        end
      end
    end

    def normalize_date(value)
      case value
      when Date
        value.strftime('%Y-%m-%d')
      when Time, DateTime
        value.strftime('%Y-%m-%d')
      when String
        stripped = value.strip
        return nil if stripped.empty?
        begin
          Date.parse(stripped).strftime('%Y-%m-%d')
        rescue ArgumentError
          nil
        end
      else
        if value.respond_to?(:strftime)
          value.strftime('%Y-%m-%d')
        else
          nil
        end
      end
    end

    def format_time(time)
      time && time.strftime('%Y-%m-%dT%H:%M:%S.%6N%z')
    end

    def volume_ids_for(key)
      synchronize do
        latest = @latest_volume_at_path[key]
        return [latest] if latest
        @volumes.each_with_object([]) do |(volume_id, info), ids|
          if volume_id == key || info[:path] == key || info[:sealed] == key
            ids << volume_id
          end
        end
      end
    end

    def effective_volume_path(volume_id, fallback)
      info = @volumes[volume_id]
      return info[:sealed] if info && info[:sealed]
      return info[:path] if info && info[:path]
      fallback
    end

    def materialize(record)
      Entry.new(
        sequence: record[:sequence],
        volume_id: record[:volume_id],
        volume: effective_volume_path(record[:volume_id], record[:volume]),
        line: record[:line],
        byte_offset: record[:byte_offset],
        occurred_at: record[:occurred_at],
        occurred_on: record[:occurred_on],
        clock: record[:clock],
        date_status: record[:date_status].to_sym,
        received_at: record[:received_at]
      )
    end

    def append(data)
      if @path
        prepare_directory
        File.open(@path, File::RDWR | File::CREAT, 0o644) do |file|
          file.flock(File::LOCK_EX)
          sync_from_disk(file)
          if data[:type] == 'entry'
            data[:sequence] = @sequence + 1
          end
          line = JSON.generate(data)
          file.seek(0, IO::SEEK_END)
          file.write(line)
          file.write("\n")
          file.flush
          file.fsync rescue nil
          @journal_offset = file.pos
          apply(data)
          file.flock(File::LOCK_UN)
        end
      else
        if data[:type] == 'entry'
          @sequence += 1
          data[:sequence] = @sequence
        end
        apply(data)
      end
      data
    end

    def sync_from_disk(file)
      return unless @journal_offset
      file.seek(@journal_offset)
      while line = file.gets
        next if line.strip.empty?
        begin
          data = JSON.parse(line, symbolize_names: true)
        rescue JSON::ParserError
          next
        end
        apply(data)
      end
      @journal_offset = file.pos
    end

    def apply(data)
      case data[:type]
      when 'volume_open'
        volume_id = data[:volume_id]
        path = data[:path]
        info = (@volumes[volume_id] ||= {})
        info[:path] = path
        @latest_volume_at_path[path] = volume_id
      when 'volume_seal'
        volume_id = data[:volume_id]
        path = data[:path]
        info = (@volumes[volume_id] ||= {})
        info[:sealed] = path
        @latest_volume_at_path.delete(info[:path]) if info[:path]
      when 'entry'
        @sequence = [@sequence, data[:sequence].to_i].max
        @entries << {
          sequence: data[:sequence],
          volume_id: data[:volume_id],
          volume: data[:volume],
          line: data[:line],
          byte_offset: data[:byte_offset],
          occurred_at: data[:occurred_at],
          occurred_on: data[:occurred_on],
          clock: data[:clock],
          date_status: data[:date_status] || 'unregistered',
          received_at: data[:received_at]
        }
      end
    end

    def load_journal
      @journal_offset = 0
      File.open(@path, File::RDONLY) do |file|
        sync_from_disk(file)
      end
    rescue SystemCallError, IOError
      @journal_offset = 0
    end

    def prepare_directory
      dir = File.dirname(@path)
      return if dir == '.' || File.directory?(dir)
      FileUtils.mkdir_p(dir)
    end
  end

  OccurrenceIndex = EventIndex
  EventLog = EventIndex
  LogIndex = EventIndex
  ReceiptIndex = EventIndex
end
