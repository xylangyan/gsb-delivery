module IceCube
  # Compares two editions of a rota (each a collection of IceCube::Schedule
  # objects) inside a finite checking window and produces a time sheet of the
  # coverage that was genuinely added or removed.
  #
  # Each occurrence is treated as the half-open interval [start_time, end_time),
  # where the end is the occurrence start plus the duration of its own calendar.
  # A point in time counts as covered by an edition when at least one of its
  # calendars is running there; overlapping shifts inside the same edition never
  # count twice. Comparisons happen on the real clock (absolute time), so
  # calendars labelled in different local time zones that cover the same actual
  # period compare as identical and never raise a change order on their own.
  #
  # The comparison is event driven from the occurrences IceCube enumerates for
  # the window: it never scans the window second by second, so the cost depends
  # on the number of boundary events rather than the length of the window.
  class ScheduleDiff
    # A half-open [start_time, end_time) interval of real clock time.
    Segment = Struct.new(:start_time, :end_time) do
      def duration
        end_time - start_time
      end

      def to_range
        start_time...end_time
      end
    end

    # Result of a comparison.
    #
    # added_segments / removed_segments are disjoint, abutment-merged segments
    # sorted by real clock time. old_total_duration / new_total_duration are the
    # effective covered durations of each edition inside the window, with every
    # overlap inside the same edition counted only once.
    Result = Struct.new(:added_segments, :removed_segments,
      :old_total_duration, :new_total_duration) do
      def added_duration
        added_segments.map(&:duration).inject(0, :+)
      end

      def removed_duration
        removed_segments.map(&:duration).inject(0, :+)
      end
    end

    class << self
      # Build the diff between the old edition and the new edition.
      #
      # @param old_schedules [Array<IceCube::Schedule>] calendars of the old rota
      # @param new_schedules [Array<IceCube::Schedule>] calendars of the new rota
      # @param window_start [Time] inclusive start of the checking window
      # @param window_end [Time] exclusive end of the checking window
      def compare(old_schedules, new_schedules, window_start, window_end)
        new(
          Array(old_schedules),
          Array(new_schedules),
          TimeUtil.ensure_time(window_start),
          TimeUtil.ensure_time(window_end)
        ).call
      end
    end

    def initialize(old_schedules, new_schedules, window_start, window_end)
      if window_end <= window_start
        raise ArgumentError, "window_end must be after window_start"
      end
      @old_schedules = old_schedules
      @new_schedules = new_schedules
      @window_start = window_start
      @window_end = window_end
    end

    def call
      old_segments = merged_coverage(@old_schedules)
      new_segments = merged_coverage(@new_schedules)
      Result.new(
        segment_set_diff(new_segments, old_segments),
        segment_set_diff(old_segments, new_segments),
        total_duration(old_segments),
        total_duration(new_segments)
      )
    end

    private

    # Expand every calendar to the occurrences that touch the window (spans:
    # true also returns a shift starting before the window and still running at
    # its start), clip each half-open occurrence to the window, and merge the
    # pieces into disjoint, abutment-joined coverage segments.
    def merged_coverage(schedules)
      pieces = schedules.flat_map do |schedule|
        schedule.occurrences_between(@window_start, @window_end, spans: true).map do |occurrence|
          clip(occurrence.start_time, occurrence.end_time)
        end
      end
      pieces.reject! { |start_time, end_time| end_time <= start_time }
      merge_pieces(pieces)
    end

    def clip(start_time, end_time)
      [
        [start_time, @window_start].max,
        [end_time, @window_end].min
      ]
    end

    # Sweep the boundary events in absolute time. A start adds one running
    # calendar, an end removes one. The edition is covered whenever the running
    # count is positive, so simultaneous starts/ends cancel at the same instant
    # and overlapping shifts keep a single, non-doubled interval. Adjacent
    # pieces (one ending exactly where the next starts) stay joined.
    def merge_pieces(pieces)
      events = []
      pieces.each do |start_time, end_time|
        events << [start_time, 1]
        events << [end_time, -1]
      end
      # Starts sort before ends at the same instant so abutting pieces (one
      # ending exactly where the next begins) stay joined into one segment.
      events.sort_by! { |time, delta| [time, -delta] }

      segments = []
      running = 0
      segment_start = nil
      events.each do |time, delta|
        previous = running
        running += delta
        if previous.zero? && running.positive?
          segment_start = time
        elsif previous.positive? && running.zero?
          segments << Segment.new(segment_start, time)
          segment_start = nil
        end
      end
      segments
    end

    # Segments covered by +primary+ but not by +secondary+, where both inputs
    # are already merged, disjoint and sorted. Adjacent resulting pieces are
    # joined back together so back-to-back changes read as one segment.
    def segment_set_diff(primary, secondary)
      pieces = []
      primary.each do |segment|
        cursor = segment.start_time
        segment_end = segment.end_time
        secondary.each do |other|
          next if other.end_time <= cursor
          break if other.start_time >= segment_end
          overlap_start = [cursor, other.start_time].max
          overlap_end = [segment_end, other.end_time].min
          if overlap_start > cursor
            pieces << [cursor, overlap_start]
          end
          cursor = overlap_end if overlap_end > cursor
          break if cursor >= segment_end
        end
        pieces << [cursor, segment_end] if cursor < segment_end
      end
      merge_pieces(pieces)
    end

    def total_duration(segments)
      segments.map(&:duration).inject(0, :+)
    end
  end
end
