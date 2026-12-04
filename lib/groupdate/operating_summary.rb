module Groupdate
  class OperatingSummary < Array
    class Row < Hash
      ALIASES = {
        bucket: [:bucket, :actual_bucket, :time, :key, :start, :period_start, :at, :actual],
        label: [:label, :display, :text, :formatted, :display_text, :formatted_bucket, :formatted_key, :display_label],
        value: [:value, :amount, :count, :total, :result],
        source: [:source, :provenance, :origin, :status, :reason, :source_type, :origin_type, :kind, :provenance_kind],
        source_bucket: [:source_bucket, :carried_from, :from_bucket, :origin_bucket, :actual_origin, :from, :previous, :prior_bucket, :result_bucket],
        group_values: [:group_values, :groups]
      }
      DERIVED = [:device, :group, :group_value]

      def initialize(bucket:, label:, value:, source:, source_bucket:, group_values:)
        super()
        self[:bucket] = bucket
        self[:label] = label
        self[:value] = value
        self[:source] = source
        @source_bucket = source_bucket
        @group_values = group_values
      end

      attr_reader :group_values

      def bucket
        self[:bucket]
      end

      alias key bucket
      alias actual_bucket bucket

      def label
        self[:label]
      end

      alias display label
      alias text label
      alias formatted label
      alias display_text label
      alias formatted_bucket label

      def value
        self[:value]
      end

      alias amount value
      alias count value
      alias total value

      def source
        self[:source]
      end

      alias provenance source
      alias origin source
      alias status source
      alias source_type source

      def source_bucket
        @source_bucket
      end

      alias carried_from source_bucket
      alias origin_bucket source_bucket
      alias from source_bucket
      alias previous source_bucket

      def device
        group_values.size == 1 ? group_values.first : group_values
      end

      alias group device
      alias group_value device

      def [](key)
        case alias_key(key)
        when :bucket
          super(:bucket)
        when :label
          super(:label)
        when :value
          super(:value)
        when :source
          super(:source)
        when :source_bucket
          source_bucket
        when :group_values
          group_values
        when :device, :group, :group_value
          device
        else
          super
        end
      end

      def fetch(key, *args, &block)
        return self[key] if canonical_key(key) || DERIVED.include?(alias_key(key))

        super
      end

      def key?(key)
        canonical_key(key) || DERIVED.include?(alias_key(key)) || super
      end
      alias has_key? key?
      alias include? key?

      def dig(key, *rest)
        value = self[key]
        rest.empty? || value.nil? ? value : value.dig(*rest)
      end

      def values_at(*keys)
        keys.map { |key| self[key] }
      end

      def to_i
        self[:value].to_i
      end

      def to_f
        self[:value].to_f
      end

      def zero?
        self[:value].zero?
      end

      def with_group_values(group_values)
        self.class.new(
          bucket: self[:bucket],
          label: self[:label],
          value: self[:value],
          source: self[:source],
          source_bucket: source_bucket,
          group_values: group_values
        )
      end

      def inspect
        "#<Groupdate::OperatingSummary::Row #{to_h.inspect} group_values=#{group_values.inspect}>"
      end

      private

      def canonical_key(key)
        normalized = alias_key(key)
        ALIASES.key?(normalized) ? normalized : nil
      end

      def alias_key(key)
        normalized = key.respond_to?(:to_sym) ? key.to_sym : key
        ALIASES.each do |canonical, names|
          return canonical if names.include?(normalized)
        end
        normalized
      end
    end

    SOURCE_RECORDED = :recorded
    SOURCE_CARRIED_FORWARD = :carried_forward
    SOURCE_NO_OPERATING_EVIDENCE = :no_operating_evidence

    attr_reader :period, :time_zone, :day_start, :week_start, :n_seconds, :options, :operating_windows

    def initialize(period:, time_zone:, day_start:, week_start:, n_seconds:, group_index:, group_count:, operating_windows:, **options)
      super()
      @period = period
      @time_zone = time_zone
      @day_start = day_start
      @week_start = week_start
      @n_seconds = n_seconds
      @group_index = group_index
      @group_count = group_count
      @operating_windows = operating_windows
      @options = options
      @series_builder = SeriesBuilder.new(
        period: period,
        time_zone: time_zone,
        day_start: day_start,
        week_start: week_start,
        n_seconds: n_seconds,
        **options.except(:windows, :allowed_windows, :operating_ranges)
      )
    end

    def generate(result, default_value:)
      devices = collect_devices(result)

      rows = devices.flat_map do |group_values|
        rows = generate_device(result, group_values, default_value)
        rows.reverse! if options[:reverse]
        rows
      end

      replace(rows)
      self
    end

    def rows
      to_a
    end

    def each
      return enum_for(:each) unless block_given?

      super
    end

    def to_h
      each_with_object({}) do |row, h|
        key = row.group_values + [row[:bucket]]
        key = key.first if key.size == 1
        h[key] = row
      end
    end

    def value_map
      each_with_object({}) do |row, h|
        key = row.group_values + [row[:bucket]]
        key = key.first if key.size == 1
        h[key] = row[:value]
      end
    end

    def keys
      to_h.keys
    end

    def values
      to_h.values
    end

    def [](key)
      if key.is_a?(Integer) || key.is_a?(Range)
        super
      else
        to_h[key]
      end
    end

    def for_device(device)
      select { |row| row.device == device }
    end

    def cast_group(group_index:, group_count:, cast_method:, key_format: nil)
      rows = map do |row|
        index = group_index < @group_index ? group_index : group_index - 1
        next row if index >= row.group_values.size

        group_values = row.group_values.dup
        value = cast_method.call(group_values[index])
        value = key_format.call(value) if key_format
        group_values[index] = value

        row.with_group_values(group_values)
      end

      replace(rows)
      self
    end

    def sources
      each_with_object({}) do |row, h|
        key = row.group_values + [row[:bucket]]
        key = key.first if key.size == 1
        h[key] = row[:source]
      end
    end

    private

    def collect_devices(result)
      from_result =
        result.keys.map do |key|
          if multiple_groups?
            key[0...@group_index] + key[(@group_index + 1)..-1]
          else
            []
          end
        end

      from_windows =
        if multiple_groups?
          windows_map.keys.compact.map { |key| Array(key) }
        else
          []
        end

      if multiple_groups? && from_result.any? && (from_result - from_windows).size == from_result.size
        from_windows = []
      end

      devices = (from_result + from_windows).uniq
      devices = [[]] if devices.empty? && !multiple_groups?
      devices
    end

    def generate_device(result, group_values, default_value)
      windows = windows_for(group_values)
      observed = observed_for(result, group_values)

      buckets = bucket_starts(observed, windows)
      records = observed

      run_active = false
      carry_present = false
      carry_value = nil
      carry_source_bucket = nil
      last_bucket = nil

      rows = buckets.map do |bucket|
        record = records[bucket_seconds(bucket)]
        operating = in_windows?(bucket, windows)
        adjacent = !last_bucket.nil?

        unless adjacent && (record || operating)
          run_active = false
          carry_present = false
          carry_value = nil
          carry_source_bucket = nil
        end

        if record
          value = record[1]
          source = SOURCE_RECORDED
          origin = bucket
          run_active = true
          carry_present = true
          carry_value = value
          carry_source_bucket = bucket
        elsif operating
          if run_active && carry_present
            value = carry_value
            source = SOURCE_CARRIED_FORWARD
            origin = carry_source_bucket
          else
            value = default_value
            source = SOURCE_NO_OPERATING_EVIDENCE
            origin = nil
          end
          run_active = true
        else
          value = default_value
          source = SOURCE_NO_OPERATING_EVIDENCE
          origin = nil
          run_active = false
          carry_present = false
          carry_value = nil
          carry_source_bucket = nil
        end

        last_bucket = bucket

        Row.new(
          bucket: bucket,
          label: label_for(bucket),
          value: value,
          source: source,
          source_bucket: origin,
          group_values: group_values
        )
      end

      rows = rows.select { |row| row[:source] == SOURCE_RECORDED } unless entire_series?
      rows
    end

    def observed_for(result, group_values)
      result.each_with_object({}) do |(key, value), h|
        bucket, key_group_values =
          if multiple_groups?
            [key[@group_index], key[0...@group_index] + key[(@group_index + 1)..-1]]
          else
            [key, []]
          end

        next unless key_group_values == group_values

        bucket = @series_builder.round_time(bucket)
        h[bucket_seconds(bucket)] ||= [bucket, value]
      end
    end

    def bucket_starts(observed, windows)
      observed_buckets = observed.values.map(&:first)
      window_buckets = windows.each_with_object([]) do |range, buckets|
        buckets.concat(buckets_in_window(range, observed_buckets))
      end

      return [] if observed_buckets.empty? && window_buckets.empty?

      first, last = series_bounds(observed_buckets, window_buckets)
      buckets_between(first, last)
    end

    def series_bounds(observed_buckets, window_buckets)
      time_range = @series_builder.time_range
      all_buckets = observed_buckets + window_buckets

      first =
        if time_range.is_a?(Range) && time_range.begin
          @series_builder.round_time(normalize_display_time(time_range.begin))
        elsif time_range.is_a?(Range) && time_range.begin.nil?
          all_buckets.min_by { |bucket| bucket_seconds(bucket) }
        else
          all_buckets.min_by { |bucket| bucket_seconds(bucket) }
        end

      last =
        if time_range.is_a?(Range) && time_range.end
          raw_finish = normalize_display_time(time_range.end)
          finish = @series_builder.round_time(raw_finish)
          finish -= step if time_range.exclude_end? && bucket_seconds(finish) == bucket_seconds(raw_finish)
          finish
        else
          all_buckets.max_by { |bucket| bucket_seconds(bucket) }
        end

      [first, last]
    end

    def buckets_in_window(range, observed_buckets)
      start = range.begin
      finish = range.end

      if start.nil?
        start = observed_buckets.min_by { |bucket| bucket_seconds(bucket) }
        return [] unless start
      end

      finish ||= observed_buckets.max_by { |bucket| bucket_seconds(bucket) }
      return [] unless finish

      bucket = @series_builder.round_time(normalize_display_time(start))
      buckets = []

      loop do
        break if bucket_seconds(bucket) >= bucket_seconds(finish)

        buckets << bucket
        next_bucket = advance(bucket)
        break if bucket_seconds(next_bucket) <= bucket_seconds(bucket)

        bucket = next_bucket
      end

      buckets
    end

    def buckets_between(first, last)
      buckets = [first]
      bucket = first

      loop do
        next_bucket = advance(bucket)
        break if bucket_seconds(next_bucket) > bucket_seconds(last)
        break if bucket_seconds(next_bucket) <= bucket_seconds(bucket)

        buckets << next_bucket
        bucket = next_bucket
      end

      buckets
    end

    def advance(bucket)
      @series_builder.round_time(bucket + step)
    end

    def step
      if period == :quarter
        3.months
      elsif period == :custom
        n_seconds
      elsif 1.respond_to?(period)
        1.send(period)
      else
        1.hour
      end
    end

    def step_seconds
      step.to_i
    end

    def label_for(bucket)
      @label_format ||= SeriesBuilder.new(
        period: period,
        time_zone: time_zone,
        day_start: day_start,
        week_start: week_start,
        n_seconds: n_seconds,
        **options.except(:operating_windows, :windows, :allowed_windows, :operating_ranges)
      ).send(:key_format)
      @label_format.call(bucket)
    end

    def in_windows?(bucket, windows)
      start_of_bucket = bucket_seconds(bucket)
      finish_of_bucket = start_of_bucket + step_seconds

      windows.any? do |range|
        start = range.begin
        finish = range.end
        next false if start && bucket_seconds(start) >= finish_of_bucket
        next false if finish && bucket_seconds(finish) <= start_of_bucket

        true
      end
    end

    def multiple_groups?
      @group_count > 1
    end

    def entire_series?
      options.key?(:series) ? options[:series] : true
    end

    def windows_for(group_values)
      key =
        if group_values.empty?
          windows_map.key?(nil) ? nil : windows_map.keys.first
        elsif group_values.size == 1
          group_values.first
        else
          group_values
        end

      value = lookup_windows(key)
      value ||= lookup_windows(key.to_s) if key.respond_to?(:to_s)

      if value.nil? && windows_map.key?(nil)
        value = windows_map[nil]
      end

      Array(value)
    end

    def lookup_windows(key)
      return windows_map[key] if windows_map.key?(key)

      windows_map.each do |window_key, value|
        return value if window_key.to_s == key.to_s
      end

      nil
    end

    def windows_map
      @windows_map ||= normalize_windows(@operating_windows)
    end

    def normalize_windows(windows)
      if windows.is_a?(Hash)
        windows.each_with_object({}) do |(key, value), h|
          if key.is_a?(Hash)
            device = key[:device] || key["device"] || key[:group] || key["group"]
            h[device] = normalize_ranges(value)
          else
            h[key] = normalize_ranges(value.is_a?(Hash) ? (value[:windows] || value["windows"] || value[:ranges] || value["ranges"] || value) : value)
          end
        end
      elsif windows.is_a?(Array) && windows.any? { |window| window.is_a?(Hash) }
        windows.each_with_object({}) do |window, h|
          device = window[:device] || window["device"] || window[:group] || window["group"]
          h[device] = normalize_ranges(window[:ranges] || window["ranges"] || window[:windows] || window["windows"] || window)
        end
      else
        {nil => normalize_ranges(windows)}
      end
    end

    def normalize_ranges(value)
      return [] if value.nil?
      return [normalize_range(value)] if value.is_a?(Range)
      return [value] if value.respond_to?(:begin) && value.respond_to?(:end) && !value.is_a?(Array)

      if value.is_a?(Array)
        if value.size == 2 && time_like?(value[0]) && time_like?(value[1])
          [Range.new(*value.map { |v| normalize_time(v) })]
        else
          value.flat_map { |item| normalize_ranges(item) }
        end
      elsif value.is_a?(Hash)
        start = value[:start] || value["start"] || value[:from] || value["from"] || value[:begin] || value["begin"]
        finish = value[:finish] || value["finish"] || value[:end] || value["end"] || value[:to] || value["to"]
        [Range.new(normalize_time(start), normalize_time(finish))]
      elsif time_like?(value)
        start = normalize_time(value)
        [Range.new(start, start + step)]
      else
        []
      end
    end

    def normalize_range(range)
      Range.new(normalize_time(range.begin), normalize_time(range.end), range.exclude_end?)
    end

    def normalize_time(value)
      return nil if value.nil?

      time =
        if value.is_a?(Date) && !value.is_a?(DateTime)
          time_zone.parse(value.to_s)
        elsif value.is_a?(String)
          ActiveSupport::TimeZone["Etc/UTC"].parse(value)
        elsif value.respond_to?(:to_time)
          value.to_time
        else
          value
        end

      time.utc
    end

    def normalize_display_time(value)
      time =
        if value.is_a?(Date) && !value.is_a?(DateTime)
          time_zone.parse(value.to_s)
        elsif value.is_a?(String)
          ActiveSupport::TimeZone["Etc/UTC"].parse(value)
        elsif value.respond_to?(:in_time_zone)
          value
        else
          value.to_time
        end

      time.in_time_zone(time_zone)
    end

    def bucket_seconds(bucket)
      bucket.to_time.to_i
    end

    def time_like?(value)
      value.respond_to?(:to_time) || value.is_a?(String)
    end
  end
end
