class Rollup
  module Ledger
    TimeSlice = Struct.new(:start, :end, keyword_init: true)

    class TimeWindow
      include Comparable

      attr_reader :start, :end

      def initialize(start_at, end_at)
        @start = Support.coerce_time(start_at)
        @end = Support.coerce_time(end_at)
        raise ArgumentError, "TimeWindow end must be after start" if @end <= @start
      end

      class << self
        def day(date)
          d = Support.coerce_date(date)
          new(Time.utc(d.year, d.month, d.day), Time.utc(d.year, d.month, d.day) + 86_400)
        end

        def hour_slice(date, start_hour, end_hour)
          d = Support.coerce_date(date)
          new(
            Time.utc(d.year, d.month, d.day, start_hour),
            Time.utc(d.year, d.month, d.day, end_hour)
          )
        end

        def from(value)
          return value if value.is_a?(TimeWindow)
          return TimeWindow.new(value.start, value.end) if value.respond_to?(:start) && value.respond_to?(:end)
          if value.is_a?(Hash)
            if value[:date] || value["date"]
              d = value[:date] || value["date"]
              sh = value[:start_hour] || value["start_hour"] || value[:start]
              eh = value[:end_hour] || value["end_hour"] || value[:end]
              return hour_slice(d, sh.to_i, eh.to_i) if sh && eh && (sh.is_a?(Numeric) || sh.to_s.match?(/\A\d+\z/))
              return day(d)
            end
            return TimeWindow.new(value[:start] || value["start"], value[:end] || value["end"])
          end
          raise ArgumentError, "Cannot build TimeWindow from #{value.inspect}"
        end
      end

      def day_date
        @start.utc.to_date
      end

      def contains?(time)
        t = Support.coerce_time(time)
        t >= @start && t < @end
      end

      def overlaps?(other)
        other = TimeWindow.from(other) unless other.is_a?(TimeWindow)
        @start < other.end && other.start < @end
      end

      def intersection(other)
        other = TimeWindow.from(other) unless other.is_a?(TimeWindow)
        s = [@start, other.start].max
        e = [@end, other.end].min
        s < e ? TimeWindow.new(s, e) : nil
      end

      def clip(day_window)
        intersection(day_window)
      end

      def subtract(other)
        other = TimeWindow.from(other) unless other.is_a?(TimeWindow)
        overlap = intersection(other)
        return [self] unless overlap
        pieces = []
        pieces << TimeWindow.new(@start, overlap.start) if overlap.start > @start
        pieces << TimeWindow.new(overlap.end, @end) if overlap.end < @end
        pieces
      end

      def duration
        @end - @start
      end

      def cover_ratio(day_window)
        clipped = clip(day_window)
        return 0.0 unless clipped
        clipped.duration / day_window.duration
      end

      def to_h
        {start: @start.utc.iso8601, end: @end.utc.iso8601}
      end

      def as_json(*)
        to_h
      end

      def ==(other)
        other.is_a?(TimeWindow) && @start == other.start && @end == other.end
      end
      alias eql? ==

      def hash
        [@start, @end].hash
      end

      def <=>(other)
        [@start, @end] <=> [other.start, other.end]
      end

      def inspect
        "#<Rollup::Ledger::TimeWindow #{@start.utc.iso8601}..#{@end.utc.iso8601}>"
      end
    end
  end
end
