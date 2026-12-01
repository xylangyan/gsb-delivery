module EDTF

  # A bounded, month-by-month report of the days an {Interval} covers.
  #
  # The museum records loan periods as EDTF intervals.  A start written
  # with month precision (such as `2024-02`) is interpreted as beginning
  # on the first day of that month; a day-precision end (such as
  # `2024-03-02`) runs to the end of that day.  Every adopted boundary is
  # inclusive, so `2024-02/2024-03-02` covers 29 days in February 2024
  # (a leap year) and 2 days in March.
  #
  # The report only walks the months of the bounded query window and
  # clips the interval's adopted day bounds to each month; it never
  # enumerates the interval, so an explicitly open end is counted up to
  # the window's end without iterating an infinite span.  An unknown end
  # (the empty end, written `2024-02/`) has no registered boundary:
  # only the days backed by written endpoints are counted, and the
  # remaining part of the window is returned as a pending range to be
  # verified rather than inventing an end day.
  #
  #     report = EDTF('2024-02/2024-03-02')
  #                .monthly_report('2024-02/2024-03')
  #     report.day_counts
  #     # => {"2024-02" => 29, "2024-03" => 2}
  #
  #     report.entries.first.tap do |row|
  #       row.days               #=> 29
  #       row.start_literal      #=> "2024-02"
  #       row.start_boundary     #=> Date(2024, 2, 1)
  #     end
  class MonthlyReport
    include Enumerable

    # The confidence basis of a month row:
    #
    # * `:confirmed` - the counted days are bounded by registered dates.
    # * `:open`      - the interval has an explicit open end or start;
    #                  the count reaches the query window's edge.
    # * `:pending`   - an unknown endpoint leaves part of the month
    #                  unverified; `days` counts only the confirmed part
    #                  and `pending_range` names the range to check.
    # * `:none`      - the month has no confirmed coverage.
    STATUSES = %i[confirmed open pending none].freeze

    # One row of a {MonthlyReport}: the confirmed days of a single month
    # inside the query window, the inclusive day span they were counted
    # from, and the original endpoint literals together with the month
    # and day boundaries adopted for the interval.
    class Entry
      ATTRIBUTES = %i[
        month days first_day last_day status pending_range
        start_literal end_literal start_boundary end_boundary
      ].freeze

      attr_reader(*ATTRIBUTES)

      def initialize(
        month:,
        days:,
        first_day:,
        last_day:,
        status:,
        pending_range:,
        start_literal:,
        end_literal:,
        start_boundary:,
        end_boundary:
      )
        @month = month
        @days = days
        @first_day = first_day
        @last_day = last_day
        @status = status
        @pending_range = pending_range
        @start_literal = start_literal
        @end_literal = end_literal
        @start_boundary = start_boundary
        @end_boundary = end_boundary
        freeze
      end

      # The month label as an EDTF month-precision date (`2024-02`).
      def month_literal
        month.edtf
      end

      def confirmed?
        status == :confirmed
      end

      def open?
        status == :open
      end

      def pending?
        status == :pending
      end

      def none?
        status == :none
      end

      def covered?
        days.positive?
      end

      # Alias for the confirmed day count.
      alias covered_days days

      # The number of days in the unverified range of this row.
      def pending_days
        pending_range ? (pending_range.end - pending_range.begin).to_i + 1 : 0
      end

      # Hash-like access by attribute or reader name (symbol or string),
      # so rows can be consumed as data as well as objects.
      def [](key)
        name = key.to_sym
        return public_send(name) if respond_to?(name)

        nil
      end

      def to_h
        ATTRIBUTES.to_h { |name| [name, public_send(name)] }
      end

      def inspect
        "#<#{self.class} #{month_literal} days=#{days} status=#{status}>"
      end
    end

    attr_reader :interval, :start_date, :end_date, :entries

    # Builds the report for `interval` over the bounded `window`.
    #
    # The window may be an EDTF period or string (an interval such as
    # `2024-02/2024-03`, a month or a year), a `Range` of dates,
    # a `[start, end]` pair, or a single date.
    def initialize(interval, window)
      unless interval.is_a?(Interval)
        raise ArgumentError, "expected an EDTF::Interval, got #{interval.class}"
      end

      @interval = interval
      @start_date, @end_date = normalize_window(window)

      if @start_date.nil? || @end_date.nil?
        raise ArgumentError, 'query window must be bounded on both ends'
      end

      if @start_date > @end_date
        raise ArgumentError, "reversed query window: #{@start_date}..#{@end_date}"
      end

      @entries = build_entries.freeze
      freeze
    end

    # Yields each month {Entry} in window order, or returns an enumerator.
    def each(&block)
      return to_enum(:each) unless block_given?

      entries.each { |entry| yield entry }
      self
    end

    # The month rows, in order.
    alias rows entries

    # Array-style access to a month row by index, or lookup by month
    # literal (`report['2024-03']`).
    def [](key)
      case key
      when ::Integer
        entries[key]
      when String, Symbol
        literal = key.to_s
        entries.find { |entry| entry.month_literal == literal }
      else
        entries[key]
      end
    end

    def size
      entries.size
    end

    alias length size

    # The query window as an inclusive range of plain dates.
    def window_range
      start_date..end_date
    end

    # Maps each month's EDTF literal to its confirmed day count:
    #   report.day_counts #=> {"2024-02" => 29, "2024-03" => 2}
    def day_counts
      entries.to_h { |entry| [entry.month_literal, entry.days] }
    end

    alias counts day_counts

    # The total number of confirmed days across all window months.
    def total_days
      entries.sum(&:days)
    end

    # Every unverified range attached to a row, in month order.
    def pending_ranges
      entries.filter_map(&:pending_range)
    end

    # True if any part of the window rests on an unknown endpoint.
    def pending?
      pending_ranges.any?
    end

    # The contiguous unverified span inside the window, or nil when the
    # interval's endpoints are all registered or explicitly open.
    def pending_range
      ranges = pending_ranges
      return nil if ranges.empty?

      ranges.reduce do |merged, range|
        if range.begin == merged.end + 1
          merged.begin..range.end
        else
          range
        end
      end
    end

    # The original EDTF literal of the interval's start end (`..` for an
    # open start and an empty string for an unknown one).
    def start_literal
      endpoint_literal(interval.from)
    end

    # The original EDTF literal of the interval's end end.
    def end_literal
      endpoint_literal(interval.to)
    end

    # The adopted inclusive start boundary (the first day of the start's
    # precision period), or nil for an open or unknown start.
    def start_boundary
      interval.begin
    end

    # The adopted inclusive end boundary (the last day of the end's
    # precision period), or nil for an open or unknown end.
    def end_boundary
      interval.end
    end

    def to_h
      {
        window: window_range,
        start_literal: start_literal,
        end_literal: end_literal,
        start_boundary: start_boundary,
        end_boundary: end_boundary,
        total_days: total_days,
        pending_range: pending_range,
        entries: entries.map(&:to_h)
      }
    end

    def inspect
      "#<#{self.class} #{start_date.iso8601}..#{end_date.iso8601} " \
        "counts=#{day_counts.inspect}>"
    end

    private

    def build_entries
      month_buckets.map { |month, first_day, last_day|
        build_entry(month, first_day, last_day)
      }
    end

    # Walks only the months the bounded window touches; unlike
    # Interval#each this never follows an open or unknown end.
    def month_buckets
      Enumerator.new do |yielder|
        cursor = ::Date.new(start_date.year, start_date.month, 1, ::Date::GREGORIAN)
        last_month = ::Date.new(end_date.year, end_date.month, 1, ::Date::GREGORIAN)

        while cursor <= last_month
          month_end = ::Date.new(cursor.year, cursor.month, -1, ::Date::GREGORIAN)
          label = EDTF::Date.new(cursor.year, cursor.month)
          yielder << [label, cursor, month_end]
          cursor = cursor.next_month
        end
      end
    end

    def build_entry(month, month_first, month_last)
      days, first_day, last_day, status, pending_range =
        if interval.to == :unknown
          unknown_end_row(month_first, month_last)
        elsif interval.from == :unknown
          unknown_start_row(month_first, month_last)
        else
          bounded_row(month_first, month_last)
        end

      Entry.new(
        month: month,
        days: days,
        first_day: first_day,
        last_day: last_day,
        status: status,
        pending_range: pending_range,
        start_literal: endpoint_literal(interval.from),
        end_literal: endpoint_literal(interval.to),
        start_boundary: interval.begin,
        end_boundary: interval.end
      )
    end

    # A fully registered interval, possibly with explicit open ends:
    # clip the adopted span (nil edges are unbounded) to the month.
    def bounded_row(month_first, month_last)
      left = interval.from.is_a?(Period) ? interval.begin : nil
      right = interval.to.is_a?(Period) ? interval.end : nil

      days, first_day, last_day = clip_span(left, right, month_first, month_last)

      status =
        if days.zero?
          :none
        elsif open_edge_at_window?(first_day, last_day)
          :open
        else
          :confirmed
        end

      [days, first_day, last_day, status, nil]
    end

    # The end is unwritten (`2024-02/`): the written start's own period
    # is the confirmed anchor; everything after it up to the window end
    # is the range awaiting verification.
    def unknown_end_row(month_first, month_last)
      if interval.from.is_a?(Period)
        anchor_left = interval.from.begin
        anchor_right = interval.from.end

        days, first_day, last_day =
          clip_span(anchor_left, anchor_right, month_first, month_last)

        pending_segment = [anchor_right + 1, end_date]
      else
        days, first_day, last_day = [0, nil, nil]
        pending_segment = [start_date, end_date]
      end

      pending_range = clip_range(pending_segment[0], pending_segment[1],
                                 month_first, month_last)

      status = row_status(days, pending_range)
      [days, first_day, last_day, status, pending_range]
    end

    # The start is unwritten (`/2024-03-02`): the written end's own
    # period is the confirmed anchor; the window before it is pending.
    def unknown_start_row(month_first, month_last)
      if interval.to.is_a?(Period)
        anchor_left = interval.to.begin
        anchor_right = interval.to.end

        days, first_day, last_day =
          clip_span(anchor_left, anchor_right, month_first, month_last)

        pending_segment = [start_date, anchor_left - 1]
      else
        days, first_day, last_day = [0, nil, nil]
        pending_segment = [start_date, end_date]
      end

      pending_range = clip_range(pending_segment[0], pending_segment[1],
                                 month_first, month_last)

      status = row_status(days, pending_range)
      [days, first_day, last_day, status, pending_range]
    end

    def row_status(days, pending_range)
      return :pending if pending_range
      return :confirmed if days.positive?

      :none
    end

    # True when a counted span reaches the query window on an explicitly
    # open side; such rows report the window-bounded confirmation.
    def open_edge_at_window?(first_day, last_day)
      return false unless interval.open?

      (interval.to == :open && last_day == end_date) ||
        (interval.from == :open && first_day == start_date)
    end

    # Inclusive overlap of the adopted span [left, right] (either edge
    # may be nil = unbounded) with a month and the query window.
    def clip_span(left, right, month_first, month_last)
      clipped_left = [left, month_first, start_date].compact.max
      clipped_right = [right, month_last, end_date].compact.min

      return [0, nil, nil] if clipped_left.nil? || clipped_right.nil? ||
                              clipped_left > clipped_right

      [(clipped_right - clipped_left).to_i + 1, clipped_left, clipped_right]
    end

    # The inclusive overlap of a candidate range with a month and the
    # query window, returned as a Date range or nil when empty.
    def clip_range(range_left, range_right, month_first, month_last)
      clipped_left = [range_left, month_first, start_date].max
      clipped_right = [range_right, month_last, end_date].min

      return nil if clipped_left > clipped_right

      clipped_left..clipped_right
    end

    def endpoint_literal(endpoint)
      case endpoint
      when :open then '..'
      when :unknown then ''
      when Period then endpoint.edtf
      else endpoint.to_s
      end
    end

    # Normalizes the accepted window shapes to inclusive plain dates.
    def normalize_window(window)
      case window
      when String
        normalize_window(EDTF.parse!(window))
      when Period
        [window.begin, window.end]
      when ::Range
        left = bound_date(window.begin, :start)
        right = bound_date(window.end, :end)
        right -= 1 if window.exclude_end?
        [left, right]
      when Array
        raise ArgumentError, 'query window needs a start and an end' if window.length != 2

        [bound_date(window.first, :start), bound_date(window.last, :end)]
      when ::Date
        [gregorian_date(window), gregorian_date(window)]
      else
        raise ArgumentError, "invalid query window: #{window.inspect}"
      end
    end

    # Resolves a window endpoint: EDTF periods contribute their adopted
    # first/last day; plain dates are taken as the day itself.
    def bound_date(value, side)
      case value
      when String
        bound_date(EDTF.parse!(value), side)
      when Period
        side == :start ? value.begin : value.end
      when ::Date
        gregorian_date(value)
      when ::Time, ::DateTime
        value.to_date
      else
        raise ArgumentError, "invalid query window bound: #{value.inspect}"
      end
    end

    def gregorian_date(date)
      ::Date.jd(date.jd, ::Date::GREGORIAN)
    end
  end

end
