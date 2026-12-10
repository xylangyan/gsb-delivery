require 'date'
require 'time'

module OAI
  module BatchHarvest
    # A single OAI-PMH datestamp bound to the archive's declared granularity.
    #
    # Two granularities matter here:
    #
    # * +:day+ archives (granularity `YYYY-MM-DD`) only ever want the original
    #   calendar date. A string such as `"2026-12-10"` is sent verbatim and a
    #   +Date+ is rendered back as `YYYY-MM-DD`; the value is never promoted to
    #   a timestamp.
    # * +:second+ archives (`YYYY-MM-DDThh:mm:ssZ`) describe one absolute
    #   instant. A window around local midnight (for example
    #   `2026-12-10T23:59:00+08:00` .. `2026-12-11T00:01:00+08:00`) crosses two
    #   local dates but stays the same pair of instants for every dispatch and
    #   retry. Time/DateTime objects are rendered as UTC `...Z`, matching
    #   OAI::Client#encode; an explicit ISO literal carrying its own offset is
    #   preserved as the wire value while +canonical_utc+ exposes the instant.
    class DatePoint
      attr_reader :raw, :granularity, :wire, :instant, :date

      def initialize(value, granularity)
        raise ArgumentError, 'date value is required' if value.nil?
        @raw = value
        @granularity = granularity.to_sym
        case @granularity
        when :day
          @date = value.is_a?(Date) && !value.is_a?(DateTime) ? value : Date.parse(value.to_s)
          @wire = value.is_a?(String) ? value.to_s : @date.strftime('%Y-%m-%d')
          @instant = Time.utc(@date.year, @date.month, @date.day)
        when :second
          @instant = normalize_instant(value)
          @wire = wire_value(value, @instant)
          @date = @instant.getutc.to_date
        else
          raise ArgumentError, "unknown granularity: #{granularity.inspect}"
        end
      end

      # The absolute instant in UTC, regardless of the original offset.
      # Uses getutc (a copy) so the stored offset-bearing instant is preserved.
      def canonical_utc
        @instant.getutc
      end

      def utc_wire
        @instant.getutc.strftime('%Y-%m-%dT%H:%M:%SZ')
      end

      # Local calendar date at the point's own offset (for offset-bearing
      # literals) or at an explicit +offset_seconds+.
      def local_date(offset_seconds = nil)
        offset = offset_seconds || @instant.utc_offset
        @instant.getlocal(offset).to_date
      end

      def to_h
        {
          'raw' => @raw.respond_to?(:iso8601) ? @raw.iso8601 : @raw.to_s,
          'granularity' => @granularity.to_s,
          'wire' => @wire,
          'instant_utc' => utc_wire
        }
      end

      def self.from_h(h)
        h = Hash(h)
        point = allocate
        granularity = h['granularity'].to_sym
        point.instance_variable_set(:@raw, h['raw'])
        point.instance_variable_set(:@granularity, granularity)
        point.instance_variable_set(:@wire, h['wire'])
        if granularity == :day
          date = Date.parse(h['wire'].to_s)
          point.instance_variable_set(:@date, date)
          point.instance_variable_set(:@instant, Time.utc(date.year, date.month, date.day))
        else
          # Parse the wire value: an explicit offset literal keeps its original
          # zone context (so midnight crossing is preserved); a UTC Z value
          # reconstructs the normalized instant.
          instant = Time.parse(h['wire'].to_s)
          point.instance_variable_set(:@instant, instant)
          point.instance_variable_set(:@date, instant.getutc.to_date)
        end
        point
      end

      def ==(other)
        other.is_a?(DatePoint) &&
          other.granularity == granularity &&
          other.canonical_utc == canonical_utc &&
          other.wire == wire
      end

      alias eql? ==

      private

      def normalize_instant(value)
        case value
        when Time then value
        when DateTime then Time.parse(value.iso8601)
        when Date then Time.utc(value.year, value.month, value.day)
        else
          parsed = Time.parse(value.to_s)
          # A bare calendar date for a second-granularity archive means midnight
          # UTC; Time.parse would otherwise interpret it in the local zone.
          value.to_s =~ /\A\d{4}-\d{2}-\d{2}\z/ ? Time.utc(parsed.year, parsed.month, parsed.day) : parsed
        end
      end

      def wire_value(value, instant)
        if value.is_a?(String) && iso_literal?(value)
          value.to_s
        else
          instant.getutc.strftime('%Y-%m-%dT%H:%M:%SZ')
        end
      end

      def iso_literal?(string)
        string =~ /\A\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?\z/
      end
    end

    # The immutable original query window of one business batch. The window is
    # snapshotted onto the batch when it is created; later batches or retries
    # never mutate it, so the periods actually dispatched can always be audited
    # from the ledger receipts.
    class DateWindow
      attr_reader :granularity, :from_point, :until_point

      def initialize(**options)
        from = options[:from]
        until_value = options[:until]
        granularity = options[:granularity]
        @granularity = granularity ? granularity.to_sym : self.class.detect(from, until_value)
        unless %i[day second].include?(@granularity)
          raise ArgumentError, "granularity must be :day or :second, got #{@granularity.inspect}"
        end
        @from_point = from.nil? ? nil : DatePoint.new(from, @granularity)
        @until_point = until_value.nil? ? nil : DatePoint.new(until_value, @granularity)
      end

      def from_wire
        @from_point&.wire
      end

      def until_wire
        @until_point&.wire
      end

      # String-keyed OAI parameters exactly as they must appear on the wire.
      def params
        result = {}
        result['from'] = from_wire if from_wire
        result['until'] = until_wire if until_wire
        result
      end

      # True when a second-granularity window spans two local calendar dates.
      # This is the "crosses local midnight" case that must keep the same pair
      # of instants instead of being re-derived as two day queries.
      def crosses_midnight?(offset_seconds = nil)
        return false unless @granularity == :second && @from_point && @until_point
        offset = offset_seconds || @from_point.instant.utc_offset
        @from_point.local_date(offset) != @until_point.local_date(offset)
      end

      # Stable identity of the original constraint set. Used to scope resumption
      # credentials so equal tokens from different archives/batches never mix.
      def fingerprint
        [
          @granularity,
          @from_point&.canonical_utc&.iso8601 || '-',
          @until_point&.canonical_utc&.iso8601 || '-'
        ].join('|')
      end

      def to_h
        {
          'granularity' => @granularity.to_s,
          'from' => @from_point&.to_h,
          'until' => @until_point&.to_h
        }
      end

      def self.from_h(h)
        h = Hash(h)
        window = allocate
        window.instance_variable_set(:@granularity, h['granularity'].to_sym)
        window.instance_variable_set(:@from_point, h['from'] ? DatePoint.from_h(h['from']) : nil)
        window.instance_variable_set(:@until_point, h['until'] ? DatePoint.from_h(h['until']) : nil)
        window
      end

      # Infer granularity from the supplied values. Explicit archive/batch
      # configuration always wins; this only handles unconfigured callers.
      def self.detect(from, until_value)
        values = [from, until_value].compact
        return :day if values.empty?
        if values.any? { |value| value.is_a?(Time) || value.is_a?(DateTime) || value.to_s.match?(/T\d{2}:\d{2}/) }
          :second
        else
          :day
        end
      end

      def ==(other)
        other.is_a?(DateWindow) && other.fingerprint == fingerprint
      end

      alias eql? ==
    end
  end
end
