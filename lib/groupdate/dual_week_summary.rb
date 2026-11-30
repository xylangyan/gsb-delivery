require "date"
require "tzinfo"

module Groupdate
  class DualWeekSummary < Hash
    class Calendar
      attr_reader :time_zone, :week_start, :shift_seconds, :occurrence, :gap_policy, :label

      def initialize(time_zone:, week_start:, shift_start:, occurrence:, gap:, label:)
        @time_zone = time_zone
        @week_start = week_start
        @shift_seconds = shift_start
        @occurrence = occurrence
        @gap_policy = gap
        @label = label || time_zone.identifier
        @boundaries = {}
      end

      def week_start_wday
        (@week_start + 1) % 7
      end

      def local(instant)
        time_zone.to_local(instant)
      end

      def week_for(instant)
        local_time = local(instant)
        date = Date.new(local_time.year, local_time.month, local_time.day)
        start_date = date - ((date.wday - week_start_wday) % 7)

        candidates = [start_date - 7, start_date, start_date + 7]
        boundary = candidates
          .filter_map { |candidate| (value = boundary_instant(candidate)) && [candidate, value] }
          .select { |_date, value| value <= instant }
          .max_by { |_date, value| value }

        boundary ? boundary[0] : start_date
      end

      def boundary_instant(date)
        @boundaries[date] ||= begin
          parts = DualWeekSummary.clock_parts(date, shift_seconds)
          periods = time_zone.periods_for_local(DateTime.new(*parts))

          case periods.size
          when 0
            gap_instant(parts)
          when 1
            DualWeekSummary.instant_for_parts(parts, periods.first.utc_total_offset)
          else
            ordered = periods
              .map { |period| [DualWeekSummary.instant_for_parts(parts, period.utc_total_offset), period] }
              .sort_by(&:first)
            _instant, period = occurrence == :first ? ordered.first : ordered.last
            DualWeekSummary.instant_for_parts(parts, period.utc_total_offset)
          end
        end
      end

      private

      def gap_instant(parts)
        wall = Time.utc(*parts).to_i
        from = Time.utc(parts[0], parts[1], parts[2]) - 172_800
        to = Time.utc(parts[0], parts[1], parts[2]) + 259_200

        time_zone.transitions_up_to(to, from).each do |transition|
          before = transition.previous_offset.utc_total_offset
          after = transition.offset.utc_total_offset
          wall_end = transition.at.to_i + before
          wall_start = transition.at.to_i + after
          next unless wall_start > wall_end && wall >= wall_end && wall < wall_start

          return gap_policy == :before ? Time.at(wall - before).utc : transition.at.to_time.utc
        end

        nil
      end
    end

    DUAL_OPTION_KEYS = [
      :dual, :dual_week, :business_week, :reports, :calendars, :calibers,
      :stations, :sites, :station, :site, :station_calendar, :station_calendars,
      :headquarters, :hq, :central, :head_office, :headquarters_calendar,
      :dual_week_summary, :dual_calendar
    ].freeze

    # Keys recognized when dual behavior is requested through group_by_week.
    WEEK_DUAL_KEYS = (DUAL_OPTION_KEYS + [
      :station_time_zone, :station_week_start, :station_shift_start,
      :headquarters_time_zone, :headquarters_week_start, :headquarters_shift_start,
      :hq_time_zone, :hq_week_start, :hq_shift_start
    ]).freeze

    ROW_ID_KEYS = [:id, :row_id, :line_id, :line_no, :row_no, :row,
      :line_number, :original_row_id, :original_row_no, :original_line_id,
      :original_line_no, :source_row_id, :source_row_no, :source_line_id,
      :source_line_no, :stable_id, :record_id].freeze
    READING_KEYS = [:reading, :value, :amount, :usage, :quantity,
      :reading_value, :observed_value, :total, :count, :consumption,
      :volume, :units, :kwh, :kwh_reading].freeze
    OBSERVED_KEYS = [:observed_at, :observation_time, :observed, :time,
      :timestamp, :read_at, :recorded_at, :at, :observed_time, :ts,
      :occurred_at, :datetime, :observed_on].freeze
    STATION_KEYS = [:station, :site, :station_id, :site_id, :location, :branch,
      :station_name, :station_code, :site_name, :site_code].freeze
    OFFSET_KEYS = [:offset, :original_offset, :observed_offset, :utc_offset,
      :offset_receipt, :original_utc_offset, :local_offset, :original_zone,
      :local_utc_offset, :source_offset, :observed_utc_offset,
      :offset_at_observation, :original_offset_receipt, :local_utc_offset_seconds].freeze
    TIME_ZONE_KEYS = [:time_zone, :timezone, :tz, :zone].freeze
    WEEK_START_KEYS = [:week_start, :week_starts_on, :first_day_of_week, :week_start_day].freeze
    SHIFT_KEYS = [:shift_start, :cutover, :cutover_time, :shift_change, :handover,
      :week_boundary, :boundary_time, :start_time, :shift, :week_shift_start,
      :business_week_start, :handover_time, :changeover].freeze
    OCCURRENCE_KEYS = [:occurrence, :boundary_occurrence, :week_boundary_occurrence,
      :ambiguous, :fall_back, :dst_occurrence, :shift_start_occurrence,
      :prefer, :preference, :disambiguation, :second_occurrence, :repeated_hour,
      :repeated_time].freeze
    GAP_KEYS = [:gap, :nonexistent, :skipped].freeze

    attr_reader :rows, :station_calendars, :headquarters_calendar, :receipts

    def self.dual_options?(options)
      DUAL_OPTION_KEYS.any? { |key| options.key?(key) || options.key?(key.to_s) }
    end

    # Builds a summary from the positional arguments accepted by the
    # Enumerable entry points. Supports an optional field, config, or field pair.
    def self.week_option?(key)
      WEEK_DUAL_KEYS.include?(key.to_sym)
    end

    def self.build(rows, args, options, &block)
      args = args.dup
      config = nil

      if args.first.is_a?(Symbol) ||
          (args.first.is_a?(String) && !time_zone?(args.first))
        options = options.merge(observed_field: args.shift)
      end

      if args.first.is_a?(Hash) || args.first.is_a?(Calendar)
        config = args.shift
      end

      if args.any? && !options.key?(:reading_field) && !options.key?("reading_field")
        value = args.shift
        options = options.merge(reading_field: value) if value.is_a?(Symbol)
      end

      raise ArgumentError, "wrong number of arguments (given #{args.size}, expected 0)" if args.any?

      new(rows, config, **options, &block)
    end

    def self.resolve_time_zone(value)
      return TZInfo::Timezone.get("Etc/UTC") if value == false || value.nil?

      if value.is_a?(TZInfo::Timezone)
        value
      elsif value.is_a?(ActiveSupport::TimeZone)
        value.tzinfo
      elsif value.respond_to?(:tzinfo) && value.tzinfo.is_a?(TZInfo::Timezone)
        value.tzinfo
      else
        name = value.to_s
        zone = ActiveSupport::TimeZone[name]
        zone ? zone.tzinfo : TZInfo::Timezone.get(name)
      end
    rescue TZInfo::InvalidTimezoneIdentifier, ArgumentError
      raise ArgumentError, "Unrecognized time zone: #{value.inspect}"
    end

    def self.time_zone?(value)
      resolve_time_zone(value)
      true
    rescue ArgumentError
      false
    end

    def self.parse_week_start(value)
      value = Groupdate.week_start if value.nil?
      # Integer inputs use Date#wday (0 = Sunday). Internally we use the
      # Groupdate day index (0 = Monday, 6 = Sunday).
      return (value - 1) % 7 if value.is_a?(Integer) && value.between?(0, 6)

      normalized = value.to_s.downcase
      index = Groupdate::Magic::DAYS.index(normalized.to_sym)
      index ||= [:mon, :tue, :wed, :thu, :fri, :sat, :sun].index(normalized[0, 3].to_sym)
      raise ArgumentError, "Unrecognized :week_start option" if index.nil?

      index
    end

    def self.parse_occurrence(value)
      case value
      when nil, 2, :second, "second", :last, "last", :later, "later"
        :second
      when 1, :first, "first", :earlier, "earlier"
        :first
      else
        value.to_s.casecmp?("first") ? :first : :second
      end
    end

    def self.parse_clock(value)
      case value
      when nil
        0
      when Numeric
        value.abs <= 24 ? (value * 3600).round : value.to_i
      when Array
        hours, minutes, seconds = value
        (hours.to_i * 3600) + (minutes.to_i * 60) + seconds.to_i
      when Hash
        value = symbolize_keys(value)
        if value.key?(:time) || value.key?(:at) || value.key?(:clock)
          parse_clock(value[:time] || value[:at] || value[:clock])
        else
          hours = value[:hour] || value[:hours] || 0
          minutes = value[:min] || value[:minute] || value[:minutes] || 0
          seconds = value[:sec] || value[:second] || value[:seconds] || 0
          parse_clock([hours, minutes, seconds])
        end
      else
        if value.respond_to?(:hour) && value.respond_to?(:min)
          (value.hour * 3600) + (value.min * 60) + (value.respond_to?(:sec) ? value.sec : 0)
        else
          text = value.to_s.strip
          if /\A[+-]?\d+(?:\.\d+)?\z/.match?(text)
            number = text.to_f
            number.abs <= 24 ? (number * 3600).round : number.to_i
          else
            match = /\A(?:.*[ T])?(\d{1,2}):(\d{2})(?::(\d{2}))?/.match(text)
            raise ArgumentError, "Unrecognized shift start: #{value.inspect}" unless match

            (match[1].to_i * 3600) + (match[2].to_i * 60) + match[3].to_i
          end
        end
      end
    end

    def self.clock_parts(date, seconds)
      days, remainder = seconds.to_i.divmod(86_400)
      date += days
      hours, remainder = remainder.divmod(3600)
      minutes, secs = remainder.divmod(60)
      [date.year, date.month, date.day, hours, minutes, secs]
    end

    def self.instant_for_parts(parts, offset)
      Time.at(Time.utc(*parts).to_i - offset).utc
    end

    def self.calendar_from(value, fallback: nil)
      return fallback if value.nil?
      return value if value.is_a?(Calendar)

      hash = value.is_a?(Hash) ? symbolize_keys(value) : {}
      time_zone = fetch(hash, *TIME_ZONE_KEYS, :station_time_zone, :site_time_zone,
        :headquarters_time_zone, :hq_time_zone)
      week_start = fetch(hash, *WEEK_START_KEYS, :station_week_start,
        :site_week_start, :headquarters_week_start, :hq_week_start)
      occurrence = fetch(hash, *OCCURRENCE_KEYS)
      gap = fetch(hash, *GAP_KEYS)

      boundary = fetch(hash, *SHIFT_KEYS)
      if boundary.is_a?(Hash)
        boundary = symbolize_keys(boundary)
        occurrence ||= fetch(boundary, *OCCURRENCE_KEYS)
        boundary = fetch(boundary, :time, :at, :clock, :start)
      end

      unless value.is_a?(Hash)
        if value.is_a?(String) || value.is_a?(Symbol)
          time_zone = value
        else
          raise ArgumentError, "Invalid calendar config: #{value.inspect}"
        end
      end

      Calendar.new(
        time_zone: resolve_time_zone(time_zone || fallback&.time_zone),
        week_start: parse_week_start(week_start.nil? && fallback ? fallback.week_start : week_start),
        shift_start: parse_clock(boundary.nil? && fallback ? fallback.shift_seconds : boundary),
        occurrence: parse_occurrence(occurrence.nil? && fallback ? fallback.occurrence : occurrence),
        gap: ((gap || fallback&.gap_policy || :shift_forward).to_sym),
        label: fetch(hash, :label, :name, :id, :station) || fallback&.label
      )
    end

    def self.fetch(hash, *keys)
      keys.each do |key|
        return hash[key] if hash.key?(key)
        string_key = key.to_s
        return hash[string_key] if hash.key?(string_key)
      end
      nil
    end

    def self.symbolize_keys(hash)
      hash.each_with_object({}) { |(key, value), result| result[key.to_sym] = value }
    end

    def initialize(rows, config = nil, **options, &block)
      super()
      @rows = rows.to_a
      @block = block
      @receipt_overrides = {}
      options = normalize_options(config, options)

      @station_calendars = build_station_calendars(options)
      @headquarters_calendar = build_headquarters_calendar(options, @station_calendars)
      @default_station_id = @station_calendars.size == 1 ? @station_calendars.keys.first : nil

      @row_id_keys = extract_keys(options, %i[row_id_key row_id_field id_key row_key], ROW_ID_KEYS)
      @reading_keys = extract_keys(options, %i[reading_key reading_field value_key value_field], READING_KEYS)
      @observed_keys = extract_keys(options, %i[time_key observed_at_key time_field observed_field field on], OBSERVED_KEYS)
      @station_keys = station_field_keys(options)
      @offset_keys = extract_keys(options, %i[offset_key receipt_key offset_field], OFFSET_KEYS)
      receipts = options[:receipts] || options["receipts"] || options[:offset_receipts] ||
        options["offset_receipts"] || options[:receipt_map] || options["receipt_map"] ||
        options[:offsets] || options["offsets"] || {}
      @receipts =
        if receipts.is_a?(Array)
          receipts.each_with_object({}) do |entry, result|
            if entry.is_a?(Hash)
              hash = symbolize_keys(entry)
              row_id = self.class.fetch(hash, :row_id, :id, :line_no, :line_id)
              offset = self.class.fetch(hash, :offset, :receipt, :utc_offset, :value)
              result[row_id] = offset unless row_id.nil?
            end
          end
        else
          receipts
        end

      recompute!
    end

    def week_start
      station_calendars.size == 1 ? station_calendars.values.first.week_start : nil
    end

    def station_totals(station_id = nil)
      return self[:station_totals] if station_id.nil?

      by_station = self[:station_totals_by_station]
      by_station[station_id] || by_station[station_id.to_s] || {}
    end

    def headquarters_totals
      self[:headquarters_totals]
    end

    def station
      self[:station_totals]
    end

    def headquarters
      self[:headquarters_totals]
    end

    def reconciliation
      self[:reconciliation]
    end

    def excluded
      self[:excluded]
    end

    def pending
      self[:pending]
    end

    def skipped
      self[:skipped]
    end

    def differences
      self[:differences]
    end

    def method_missing(name, *args, &block)
      if args.empty? && block.nil? && key?(name)
        self[name]
      elsif args.empty? && block.nil? && key?(name.to_s)
        self[name.to_s]
      else
        super
      end
    end

    def respond_to_missing?(name, include_private = false)
      key?(name) || key?(name.to_s) || super
    end

    def recompute!
      clear_results
      @rows.each { |row| process_row(row) }
      publish_results
      self
    end

    def refresh(rows = nil)
      @rows = rows.to_a if rows
      recompute!
    end

    def resolve(row_id, offset = nil, **options)
      receipt = offset.nil? ? (options[:offset] || options[:receipt]) : offset
      raise ArgumentError, "offset receipt required" if receipt.nil?

      @receipt_overrides[row_id] = receipt
      @receipt_overrides[row_id.to_s] = receipt
      recompute!
    end
    alias resolve! resolve
    alias add_offset_receipt resolve

    def add_receipts(receipts)
      receipts.each do |row_id, receipt|
        @receipt_overrides[row_id] = receipt
        @receipt_overrides[row_id.to_s] = receipt
      end
      recompute!
    end
    alias apply_receipts add_receipts

    def total(calendar = :station)
      case calendar.to_sym
      when :station, :site, :stations, :sites
        self[:station_totals]
      when :headquarters, :hq, :central, :head_office
        self[:headquarters_totals]
      else
        raise ArgumentError, "Unknown calendar: #{calendar.inspect}"
      end
    end

    private

    def normalize_options(config, options)
      options = options.dup

      case config
      when nil
        # keyword-only
      when Hash
        options = symbolize_keys(config).merge(options)
      when Symbol
        options = options.merge(observed_field: config)
      when String
        if self.class.time_zone?(config)
          options = options.merge(time_zone: config)
        else
          options = options.merge(observed_field: config)
        end
      else
        options = options.merge(station_calendar: config)
      end

      if options[:dual].is_a?(Hash)
        options = options.merge(symbolize_keys(options[:dual]))
      end
      if options[:business_week].is_a?(Hash)
        options = options.merge(symbolize_keys(options[:business_week]))
      end

      reports = options[:reports] || options[:calendars] || options[:calibers]
      if reports.is_a?(Hash)
        reports = symbolize_keys(reports)
        options = options.merge(
          stations: options[:stations] || reports[:stations] || reports[:station] ||
            reports[:sites] || reports[:site],
          headquarters: options[:headquarters] || reports[:headquarters] || reports[:hq] ||
            reports[:central]
        )
      end

      options = merge_flat_calendars(options)
      options
    end

    def merge_flat_calendars(options)
      station = flat_calendar_options(options, :station, :site)
      headquarters = flat_calendar_options(options, :headquarters, :hq, :central)

      if station && !options.key?(:stations) && !options.key?(:sites) &&
          !options.key?(:station_calendar) && !options.key?(:headquarters_calendar)
        id = options[:station_id] || options[:site_id] || "station"
        options = options.merge(stations: {id => station})
      end
      if headquarters && !options.key?(:headquarters_calendar) &&
          !options.key?(:headquarters) && !options.key?(:hq) && !options.key?(:central)
        options = options.merge(headquarters: headquarters)
      end
      options
    end

    def flat_calendar_options(options, *prefixes)
      keys = []
      prefixes.each do |prefix|
        TIME_ZONE_KEYS.each { |key| keys << :"#{prefix}_#{key}" }
        WEEK_START_KEYS.each { |key| keys << :"#{prefix}_#{key}" }
        SHIFT_KEYS.each { |key| keys << :"#{prefix}_#{key}" }
        OCCURRENCE_KEYS.each { |key| keys << :"#{prefix}_#{key}" }
      end
      keys << :headquarters_zone if prefixes.include?(:headquarters)
      keys << :hq_zone if prefixes.include?(:headquarters)

      found = keys.any? { |key| options.key?(key) || options.key?(key.to_s) }
      return nil unless found

      config = {}
      prefixes.each do |prefix|
        TIME_ZONE_KEYS.each do |key|
          value = options[:"#{prefix}_#{key}"] || options["#{prefix}_#{key}"]
          config[:time_zone] ||= value
        end
        WEEK_START_KEYS.each do |key|
          value = options[:"#{prefix}_#{key}"] || options["#{prefix}_#{key}"]
          config[:week_start] ||= value
        end
        SHIFT_KEYS.each do |key|
          value = options[:"#{prefix}_#{key}"] || options["#{prefix}_#{key}"]
          config[:shift_start] ||= value
        end
        OCCURRENCE_KEYS.each do |key|
          value = options[:"#{prefix}_#{key}"] || options["#{prefix}_#{key}"]
          config[:occurrence] ||= value
        end
      end
      config[:label] = options[:station_label] if prefixes.include?(:station) && options[:station_label]
      config
    end

    def build_station_calendars(options)
      stations = options[:stations] || options[:sites]

      calendars =
        if stations.is_a?(Hash)
          stations.each_with_object({}) do |(id, value), result|
            result[id] = self.class.calendar_from(value)
          end
        elsif stations.is_a?(Array)
          stations.each_with_object({}) do |value, result|
            hash = value.is_a?(Hash) ? symbolize_keys(value) : {}
            id = self.class.fetch(hash, :id, :station, :site, :name)
            calendar = self.class.calendar_from(value)
            result[id || calendar.label] = calendar
          end
        else
          single = single_station_calendar(options)
          if single
            {station_id_from(options) => single}
          elsif options.key?(:time_zone) || options.key?(:timezone) ||
              options.key?(:tz) || options.key?(:zone) || options.key?(:station_calendar)
            {station_id_from(options) => self.class.calendar_from(options)}
          else
            {}
          end
        end

      if calendars.empty?
        raise ArgumentError, "No station calendar configured"
      end

      calendars
    end

    def single_station_calendar(options)
      value = options[:station_calendar] || options[:station] || options[:site]
      return nil if value.nil?
      return self.class.calendar_from(value) if value.is_a?(Calendar)
      return nil unless value.is_a?(Hash)

      hash = symbolize_keys(value)
      config_hash = (hash.keys & (TIME_ZONE_KEYS + WEEK_START_KEYS + SHIFT_KEYS + OCCURRENCE_KEYS)).any?
      config_hash ? self.class.calendar_from(hash) : nil
    end

    def station_id_from(options)
      value = options[:station_id] || options[:site_id]
      value.nil? ? "station" : value
    end

    def build_headquarters_calendar(options, station_calendars)
      value = options[:headquarters_calendar] || options[:headquarters] ||
        options[:hq] || options[:central]

      if value.nil?
        return station_calendars.values.first if station_calendars.size == 1
        raise ArgumentError, "No headquarters calendar configured"
      end

      self.class.calendar_from(value)
    end

    def extract_keys(options, option_keys, defaults)
      keys = option_keys.filter_map { |key| options[key] || options[key.to_s] }
      keys = defaults if keys.empty?
      keys.map(&:to_sym).uniq
    end

    def station_field_keys(options)
      keys = []
      %i[station_key site_key station_field site_field].each do |key|
        value = options[key] || options[key.to_s]
        keys << value if value
      end

      if keys.empty?
        %i[station site].each do |key|
          value = options[key] || options[key.to_s]
          keys << value if value.is_a?(Symbol) || (value.is_a?(String) && !self.class.time_zone?(value))
        end
      end

      keys.empty? ? STATION_KEYS : keys.map(&:to_sym).uniq
    end

    def clear_results
      @station_totals_by_station = {}
      @station_counts_by_station = {}
      @headquarters_totals = {}
      @headquarters_counts = {}
      @reconciliation = []
      @differences = []
      @pending = []
      @skipped = []
      @invalid = []
      @included = []
    end

    def publish_results
      single = @station_calendars.size <= 1
      flat_station_totals = single ? (@station_totals_by_station.values.first || {}) : nil
      flat_station_counts = single ? (@station_counts_by_station.values.first || {}) : nil

      station_totals = flat_station_totals || nested_copy(@station_totals_by_station)
      headquarters_totals = sort_hash(@headquarters_totals)

      self[:station_totals] = station_totals
      self[:station] = station_totals
      self[:station_by_week] = station_totals
      self[:station_week_totals] = station_totals
      self[:site_totals] = station_totals
      self[:stations_totals] = station_totals
      self[:station_totals_by_station] = nested_copy(@station_totals_by_station)
      self[:station_totals_by_site] = self[:station_totals_by_station]
      self[:station_counts] = flat_station_counts || nested_copy(@station_counts_by_station)
      self[:station_counts_by_station] = nested_copy(@station_counts_by_station)
      self[:headquarters_totals] = headquarters_totals
      self[:headquarters] = headquarters_totals
      self[:headquarters_by_week] = headquarters_totals
      self[:headquarters_week_totals] = headquarters_totals
      self[:headquarters_counts] = sort_hash(@headquarters_counts)
      self[:hq_totals] = headquarters_totals
      self[:central_totals] = headquarters_totals
      self[:totals] = {station: station_totals, headquarters: headquarters_totals}
      self[:by_week] = {station: station_totals, headquarters: headquarters_totals}
      self[:station_grand_total] = grand_total(station_totals)
      self[:headquarters_grand_total] = grand_total(headquarters_totals)
      week_reconciliation = reconciliation_by_week()

      self[:reconciliation] = @reconciliation
      self[:week_reconciliation] = @reconciliation
      self[:station_week_reconciliation] = week_reconciliation[:by_station_week]
      self[:headquarters_week_reconciliation] = week_reconciliation[:by_headquarters_week]
      self[:reconciliation_by_row_id] = @reconciliation.to_h { |record| [record[:row_id], record] }
      self[:row_reconciliation] = self[:reconciliation_by_row_id]
      self[:reconciliation_by_week] = week_reconciliation
      self[:week_pair_reconciliation] = week_reconciliation[:by_week_pair]
      self[:week_pair_totals] = week_reconciliation[:by_week_pair]
      self[:matched_by_week] = week_reconciliation[:by_week_pair]
      self[:differences] = @differences
      self[:week_differences] = @differences
      self[:excluded] = unaccounted_records
      self[:unaccounted] = self[:excluded]
      self[:pending] = @pending
      self[:ambiguous] = @pending
      self[:awaiting_receipt] = @pending
      self[:skipped] = @skipped
      self[:nonexistent] = @skipped
      self[:no_valid_instant] = @skipped
      self[:invalid] = @invalid
      self[:included] = @included
      self[:rows] = @reconciliation
      self[:station_calendars] = @station_calendars
      self[:headquarters_calendar] = @headquarters_calendar
    end

    def grand_total(totals)
      case totals
      when Hash
        if totals.empty?
          0
        elsif totals.values.all? { |value| value.is_a?(Numeric) }
          totals.values.sum
        else
          totals.transform_values { |value| grand_total(value) }
        end
      else
        0
      end
    end

    def nested_copy(hash)
      hash.each_with_object({}) { |(key, value), result| result[key] = sort_hash(value) }
    end

    def sort_hash(hash)
      hash.sort_by { |key, _value| key.is_a?(Date) ? [0, key] : [1, key.to_s] }.to_h
    end

    def process_row(row)
      if row.is_a?(Array)
        row_id, station_id, reading, observed = row[0], row[1], row[2], row[3]
        station_id ||= @default_station_id
        receipt_source = nil
      else
        row_id = value_for(row, @row_id_keys)
        station_id = station_id_for(row)
        reading = numeric_reading(value_for(row, @reading_keys))
        observed = observed_value(row)
        receipt_source = row
      end

      station_calendar = station_calendar_for(station_id)

      unless station_calendar
        exclude(row_id, station_id, :unknown_station, observed)
        return
      end

      reading = numeric_reading(reading)
      observed = observed_time_from_hash(observed)
      parsed = parse_observed(observed)

      if parsed[:error]
        exclude(row_id, station_id, :invalid_observation, observed,
          error: parsed[:error], reading: reading)
        return
      end

      if parsed[:explicit]
        add_included(row_id, station_id, reading, observed, parsed[:instant],
          station_calendar, @headquarters_calendar)
        return
      end

      process_local_time(row_id, station_id, reading, observed, parsed[:parts],
        station_calendar, receipt_source)
    end

    def process_local_time(row_id, station_id, reading, observed, parts,
                           station_calendar, receipt_source)
      periods = station_calendar.time_zone.periods_for_local(DateTime.new(*parts))

      if periods.empty?
        @skipped << {
          row_id: row_id,
          station: station_id,
          reading: reading,
          observed_at: observed,
          status: :skipped,
          reason: :nonexistent_local_time,
          local_time: format_parts(parts),
          valid_time: false
        }
        return
      end

      candidates = periods.map do |period|
        instant = self.class.instant_for_parts(parts, period.utc_total_offset)
        {
          period: period,
          instant: instant,
          offset: period.utc_total_offset,
          abbreviation: period.abbreviation.to_s
        }
      end

      receipt = receipt_for(row_id, receipt_source)

      if receipt
        selected = select_by_receipt(candidates, receipt)
        if selected.nil?
          exclude(row_id, station_id, :offset_receipt_mismatch, observed,
            reading: reading, local_time: format_parts(parts),
            valid_offsets: candidates.map { |candidate| offset_label(candidate[:offset], candidate[:abbreviation]) },
            receipt: receipt, candidates: candidate_details(candidates, station_calendar))
          return
        end
        candidates = [selected]
      end

      if candidates.size == 1
        candidate = candidates.first
        add_included(row_id, station_id, reading, observed, candidate[:instant],
          station_calendar, @headquarters_calendar, offset: candidate[:offset])
        return
      end

      details = candidate_details(candidates, station_calendar)
      station_weeks = details.map { |detail| detail[:station_week] }.uniq
      headquarters_weeks = details.map { |detail| detail[:headquarters_week] }.uniq

      if station_weeks.size == 1 && headquarters_weeks.size == 1
        candidate = candidates.first
        add_included(row_id, station_id, reading, observed, candidate[:instant],
          station_calendar, @headquarters_calendar, offset: candidate[:offset],
          stable_candidates: details)
      else
        @pending << {
          row_id: row_id,
          station: station_id,
          reading: reading,
          observed_at: observed,
          status: :pending,
          reason: :ambiguous_local_time,
          local_time: format_parts(parts),
          candidates: details,
          assignments: details.map { |detail| {station_week: detail[:station_week], headquarters_week: detail[:headquarters_week]} },
          station_weeks: station_weeks,
          headquarters_weeks: headquarters_weeks
        }
      end
    end

    def add_included(row_id, station_id, reading, observed, instant, station_calendar,
                     headquarters_calendar, offset: nil, stable_candidates: nil)
      station_week = station_calendar.week_for(instant)
      headquarters_week = headquarters_calendar.week_for(instant)
      local = station_calendar.local(instant)

      (@station_totals_by_station[station_id] ||= {})[station_week] =
        (@station_totals_by_station[station_id][station_week] || 0) + reading
      (@station_counts_by_station[station_id] ||= {})[station_week] =
        (@station_counts_by_station[station_id][station_week] || 0) + 1
      @headquarters_totals[headquarters_week] =
        (@headquarters_totals[headquarters_week] || 0) + reading
      @headquarters_counts[headquarters_week] =
        (@headquarters_counts[headquarters_week] || 0) + 1

      record = {
        row_id: row_id,
        id: row_id,
        station: station_id,
        reading: reading,
        value: reading,
        observed_at: observed,
        status: :counted,
        instant: instant,
        local_time: format_local(local),
        offset: offset || local.utc_offset,
        station_week: station_week,
        headquarters_week: headquarters_week,
        same_week: station_week == headquarters_week
      }
      record[:stable_candidates] = stable_candidates if stable_candidates
      @included << record
      @reconciliation << record
      @differences << record unless record[:same_week]
      record
    end

    def candidate_details(candidates, station_calendar)
      candidates.map do |candidate|
        instant = candidate[:instant]
        local = station_calendar.local(instant)
        {
          instant: instant,
          local_time: format_local(local),
          offset: candidate[:offset],
          offset_label: offset_label(candidate[:offset], candidate[:abbreviation]),
          station_week: station_calendar.week_for(instant),
          headquarters_week: @headquarters_calendar.week_for(instant)
        }
      end
    end

    def exclude(row_id, station_id, reason, observed, **details)
      record = {
        row_id: row_id,
        station: station_id,
        observed_at: observed,
        status: :excluded,
        reason: reason
      }.merge(details)
      @invalid << record
      record
    end

    def unaccounted_records
      (@pending + @skipped + @invalid)
    end

    def reconciliation_by_week
      by_station_week = @included.each_with_object({}) do |record, result|
        bucket = (result[record[:station_week]] ||= {total: 0, row_ids: []})
        bucket[:total] += record[:reading]
        bucket[:row_ids] << record[:row_id]
      end
      by_headquarters_week = @included.each_with_object({}) do |record, result|
        bucket = (result[record[:headquarters_week]] ||= {total: 0, row_ids: []})
        bucket[:total] += record[:reading]
        bucket[:row_ids] << record[:row_id]
      end
      by_week_pair = @included.each_with_object({}) do |record, result|
        key = [record[:station_week], record[:headquarters_week]]
        bucket = (result[key] ||= {total: 0, row_ids: []})
        bucket[:total] += record[:reading]
        bucket[:row_ids] << record[:row_id]
      end

      {
        by_station_week: by_station_week,
        by_headquarters_week: by_headquarters_week,
        by_week_pair: by_week_pair
      }
    end

    def station_id_for(row)
      value = value_for(row, @station_keys)
      value.nil? ? @default_station_id : value
    end

    def station_calendar_for(station_id)
      return @station_calendars[station_id] if @station_calendars.key?(station_id)
      return @station_calendars[station_id.to_s] if @station_calendars.key?(station_id.to_s)

      symbol_key = station_id.to_sym
      return @station_calendars[symbol_key] if @station_calendars.key?(symbol_key)

      # With a single calendar there is no ambiguity about which station
      # calendar applies, even if rows use a different station label.
      @station_calendars.size == 1 ? @station_calendars.values.first : nil
    end

    def numeric_reading(value)
      case value
      when nil then 1
      when Numeric then value
      when String
        if /\A[+-]?\d+\z/.match?(value.strip)
          value.to_i
        elsif /\A[+-]?\d+\.\d+\z/.match?(value.strip)
          value.to_f
        else
          1
        end
      else
        value.respond_to?(:to_d) ? value.to_d : 1
      end
    end

    def observed_value(row)
      @block ? @block.call(row) : value_for(row, @observed_keys)
    end

    def value_for(row, keys)
      if row.is_a?(Hash)
        keys.each do |key|
          return row[key] if row.key?(key)
          string_key = key.to_s
          return row[string_key] if row.key?(string_key)
        end
      elsif row.respond_to?(:to_h)
        begin
          hash = row.to_h
          if hash.is_a?(Hash)
            keys.each do |key|
              return hash[key] if hash.key?(key)
              string_key = key.to_s
              return hash[string_key] if hash.key?(string_key)
            end
          end
        rescue StandardError
          # Fall through to method lookup.
        end
      end

      keys.each do |key|
        return row.public_send(key) if row.respond_to?(key)
      end
      nil
    end

    def receipt_for(row_id, row)
      override = @receipt_overrides[row_id] || @receipt_overrides[row_id.to_s]
      return override unless override.nil?

      from_receipts = @receipts[row_id] || @receipts[row_id.to_s]
      return from_receipts unless from_receipts.nil?

      receipt = value_for(row, @offset_keys)
      return nil if receipt.nil?
      return nil if receipt.is_a?(String) && receipt.strip.empty?

      receipt
    end

    def observed_time_from_hash(value)
      if value.is_a?(Hash) && @observed_keys.size == 1
        key = @observed_keys.first
        hash = symbolize_keys(value)
        return hash[key] if hash.key?(key)
      end
      value
    end

    def parse_observed(value)
      case value
      when nil
        {error: "missing observation time"}
      when Time
        {explicit: true, instant: value.getutc}
      when DateTime
        {explicit: true, instant: value.to_time.getutc}
      when Date
        {parts: [value.year, value.month, value.day, 0, 0, 0]}
      when Numeric
        if value.abs >= 100_000_000
          {explicit: true, instant: Time.at(value).utc}
        else
          {error: "invalid observation time"}
        end
      when Hash
        parse_observed_hash(value)
      when String
        parse_observed_string(value)
      else
        if defined?(ActiveSupport::TimeWithZone) && value.is_a?(ActiveSupport::TimeWithZone)
          {explicit: true, instant: value.to_time.getutc}
        elsif value.respond_to?(:to_time)
          {explicit: true, instant: value.to_time.getutc}
        else
          {error: "invalid observation time"}
        end
      end
    end

    def parse_observed_hash(value)
      hash = symbolize_keys(value)
      instant = hash[:instant] || hash[:utc] || hash[:epoch] || hash[:timestamp]
      return parse_observed(instant) unless instant.nil?

      local = hash[:local] || hash[:local_time] || hash[:time] ||
        hash[:observed_at] || hash[:wall] || hash[:wall_clock] || hash[:clock]
      return {error: "invalid observation time"} if local.nil?

      parsed = parse_observed(local)
      return parsed if parsed[:explicit] || parsed[:error]

      offset = hash[:offset] || hash[:utc_offset] || hash[:offset_receipt]
      return parsed if offset.nil?

      matcher = parse_receipt(offset)
      return parsed unless matcher[:kind] == :offset

      {explicit: true, instant: self.class.instant_for_parts(parsed[:parts], matcher[:seconds])}
    end

    def parse_observed_string(string)
      text = string.to_s.strip
      return {error: "invalid observation time"} if text.empty?

      parsed = Date._parse(text)
      return {error: "invalid observation time"} if parsed[:year].nil? || parsed[:mon].nil? || parsed[:mday].nil?

      sec = parsed[:sec] || 0
      fraction = parsed[:sec_fraction] ? parsed[:sec_fraction].to_f : 0
      parts = [
        parsed[:year], parsed[:mon], parsed[:mday],
        parsed[:hour] || 0, parsed[:min] || 0, sec.to_i
      ]

      if !parsed[:offset].nil?
        instant = self.class.instant_for_parts(parts, parsed[:offset].to_i) + fraction
        {explicit: true, instant: instant}
      else
        {parts: parts}
      end
    end

    def select_by_receipt(candidates, receipt)
      matcher = parse_receipt(receipt)

      case matcher[:kind]
      when :offset
        candidates.find { |candidate| candidate[:offset] == matcher[:seconds] }
      when :abbreviation
        candidates.find { |candidate| candidate[:abbreviation].casecmp?(matcher[:value]) }
      when :index
        candidates[matcher[:index]]
      when :dst
        candidates.find { |candidate| !!candidate[:period].dst? == matcher[:value] }
      when :instant
        candidates.find { |candidate| candidate[:instant] == matcher[:value] }
      end
    end

    def parse_receipt(receipt)
      case receipt
      when Integer
        {kind: :offset, seconds: receipt.abs <= 24 ? receipt * 3600 : receipt}
      when Float
        {kind: :offset, seconds: receipt.abs <= 24 ? (receipt * 3600).round : receipt.to_i}
      when Time
        {kind: :instant, value: receipt.getutc}
      when :first, "first", :earlier, "earlier"
        {kind: :index, index: 0}
      when :second, "second", :last, "last", :later, "later"
        {kind: :index, index: 1}
      when :dst, "dst", :daylight, "daylight", :edt, "edt"
        {kind: :dst, value: true}
      when :standard, "standard", :std, "std", :est, "est"
        {kind: :dst, value: false}
      else
        text = receipt.to_s.strip
        if (match = /\A([+-])(\d{1,2}):?(\d{2})(?::?(\d{2}))?\z/.match(text))
          seconds = (match[2].to_i * 3600) + (match[3].to_i * 60) + match[4].to_i
          seconds *= -1 if match[1] == "-"
          {kind: :offset, seconds: seconds}
        elsif /\A[+-]?\d+\z/.match?(text)
          number = text.to_i
          {kind: :offset, seconds: number.abs <= 24 ? number * 3600 : number}
        elsif text.casecmp?("utc") || text.casecmp?("gmt") || text.casecmp?("z")
          {kind: :offset, seconds: 0}
        else
          {kind: :abbreviation, value: text}
        end
      end
    end

    def format_local(local)
      local.strftime("%Y-%m-%d %H:%M:%S %z")
    end

    def format_parts(parts)
      format("%04d-%02d-%02d %02d:%02d:%02d", *parts)
    end

    def offset_label(offset, abbreviation = nil)
      sign = offset.negative? ? "-" : "+"
      hours, remainder = offset.abs.divmod(3600)
      minutes, seconds = remainder.divmod(60)
      label = format("%s%02d:%02d", sign, hours, minutes)
      label += format(":%02d", seconds) if seconds != 0
      abbreviation && !abbreviation.empty? ? "#{label} (#{abbreviation})" : label
    end

    def symbolize_keys(hash)
      self.class.symbolize_keys(hash)
    end
  end
end
