module EDTF

  # A ledger keeps original collection stamps (EDTF::DateTime values)
  # and looks the same tickets up in two independent books:
  #
  # * the old inspection book, by the local calendar date written on the
  #   stamp (a T24 stamp belongs to the day it was written on), and
  # * the UTC book, by the actual UTC period the stamp covers.
  #
  # A stamp precise to the second is a point; minute and hour stamps cover
  # the whole unit starting at the written time, its right end excluded.
  # Floating stamps (no offset written) stay out of the UTC book until the
  # roster confirms the offset of their station and batch. A stamp that
  # already carries an offset (or Z) enters the UTC book at once and is
  # never touched by later roster entries.
  #
  # Two tickets may resolve to the same UTC instant (for example a local
  # T24 stamp and a Z stamp): they stay separate tickets and both match.
  # Every roster change opens a new edition; earlier editions and the
  # original written values remain available unchanged.
  class Ledger

    # Offsets the roster keeps, in whole minutes.
    module Offset
      module_function

      def coerce(value)
        case value
        when nil
          nil
        when Integer
          value
        when String
          parse(value)
        else
          raise ArgumentError, "invalid offset: #{value.inspect}"
        end
      end

      def parse(string)
        return 0 if %w[Z UTC].include?(string.upcase)

        match = /\A([+-])(\d{2}):?(\d{2})\z/.match(string)
        raise ArgumentError, "invalid offset: #{string.inspect}" unless match

        sign = match[1] == '-' ? -1 : 1
        sign * (match[2].to_i * 60 + match[3].to_i)
      end
    end

    # One roster correction: which station and batch got which offset.
    Revision = Struct.new(:number, :station, :batch, :offset) do
      def initialize(*)
        super
        freeze
      end
    end

    # The station/batch to offset roster. Confirmations are append-only;
    # correcting an offset adds a revision instead of erasing the old one.
    class Roster
      attr_reader :revisions

      def initialize
        @offsets = {}
        @revisions = []
      end

      # Records the offset (minutes, or a string such as "+02:00" or "Z")
      # of a station and batch; returns the new 1-based revision number.
      # A zero offset must be given as 0 or "Z", never as nil.
      def confirm(station, batch, offset)
        minutes = Offset.coerce(offset)
        raise ArgumentError, 'missing offset; use 0 or "Z" for UTC' if minutes.nil?

        @offsets[[station, batch]] = minutes
        @revisions << Revision.new(@revisions.size + 1, station, batch, minutes)
        @revisions.size
      end

      # The confirmed offset in minutes, or nil while unconfirmed.
      def offset(station, batch)
        @offsets[[station, batch]]
      end

      def confirmed?(station, batch)
        @offsets.key?([station, batch])
      end
    end

    # A half-open UTC window [start, finish); bounds are epoch seconds,
    # kept as Rational values so fractional seconds stay exact.
    class Window
      attr_reader :start, :finish

      # Builds a window from two EDTF or Ruby time values or strings.
      def self.parse(start_string, finish_string)
        new(EDTF.parse!(start_string), EDTF.parse!(finish_string))
      end

      def initialize(start, finish)
        @start = tick(start)
        @finish = tick(finish)
        raise ArgumentError, 'reversed window' if @finish < @start

        freeze
      end

      # A point is covered at the start and excluded at the finish.
      def cover_point?(point)
        start <= point && point < finish
      end

      # True if a half-open [first, last) period meets the window.
      def overlap?(first, last)
        return cover_point?(first) if first == last

        first < finish && start < last
      end

      # True if the whole period lies within the window.
      def contain?(first, last)
        return cover_point?(first) if first == last

        start <= first && last <= finish
      end

      def to_s
        "[#{::Time.at(start, in: 0).utc.iso8601}, " \
          "#{::Time.at(finish, in: 0).utc.iso8601})"
      end

      private

      def tick(value)
        value.to_r
      rescue NoMethodError
        raise ArgumentError, "not a time value: #{value.inspect}"
      end
    end

    # The actual compared range of an edition. first and last are epoch
    # seconds (Rational); equal bounds mark a point. zone is the offset in
    # minutes the bounds are rendered in (0 for UTC ranges).
    class Coverage
      attr_reader :first, :last, :zone

      def initialize(first, last, zone = 0)
        @first = first
        @last = last
        @zone = zone
        freeze
      end

      def point?
        first == last
      end

      def first_time
        ::Time.at(first, in: zone * 60)
      end

      def last_time
        ::Time.at(last, in: zone * 60)
      end

      def to_s
        return first_time.iso8601 if point?

        "#{first_time.iso8601}...#{last_time.iso8601} " \
          '(right end excluded)'
      end
    end

    # One original ticket: its number, its untouched stamp, its station
    # and batch, and the local calendar date the stamp was written on.
    # The written literal is kept verbatim: everyday parsing normalizes a
    # T24 stamp to the next day's midnight, but the old book must keep the
    # original spelling and the day it was written on.
    class Ticket
      WRITTEN_DATE = /\A(-?\d{4,})-(\d{2})-(\d{2})/.freeze
      T24_LITERAL = /T24(?::|\/|\z)/.freeze

      attr_reader :number, :stamp, :station, :batch, :written_date, :source

      def initialize(number, stamp, station: nil, batch: nil)
        @source = stamp if stamp.is_a?(::String)
        stamp = EDTF.parse!(stamp) if stamp.is_a?(::String)
        unless stamp.is_a?(DateTime)
          raise ArgumentError, "not a date-time stamp: #{stamp.inspect}"
        end

        @number = number
        @stamp = stamp
        @station = station
        @batch = batch
        @written_date = written_calendar_date
        freeze
      end

      def floating?
        stamp.floating?
      end

      def t24?
        source ? T24_LITERAL.match?(source) : stamp.t24?
      end

      def precision
        stamp.precision
      end

      # The original written literal, T24 and floating forms included.
      def original
        source || stamp.edtf
      end

      private

      def written_calendar_date
        if source
          match = WRITTEN_DATE.match(source)
          if match && T24_LITERAL.match?(source)
            return ::Date.new(match[1].to_i, match[2].to_i, match[3].to_i,
                              ::Date::GREGORIAN)
          end
        elsif stamp.t24?
          return stamp.begin.prev_day
        end

        stamp.begin
      end
    end

    # The state of one ticket in one edition. A floating ticket whose
    # station and batch have no roster entry yet is pending: it keeps its
    # local coverage but has no UTC coverage.
    class Edition
      attr_reader :ticket, :revision, :status, :offset,
                  :local_coverage, :utc_coverage

      def initialize(ticket, revision, roster)
        @ticket = ticket
        @revision = revision
        stamp = ticket.stamp
        span = DateTime.span(stamp)

        @local_coverage =
          Coverage.new(stamp.to_r, stamp.to_r + span, stamp.offset || 0)

        if stamp.floating?
          @offset = roster.offset(ticket.station, ticket.batch)
          if @offset.nil?
            @status = :pending
            @utc_coverage = nil
          else
            @status = :ready
            first = stamp.to_r - @offset * 60
            @utc_coverage = Coverage.new(first, first + span)
          end
        else
          @status = :ready
          @offset = stamp.offset
          @utc_coverage = Coverage.new(stamp.to_r, stamp.to_r + span)
        end

        freeze
      end

      def ready?
        status == :ready
      end

      def pending?
        status == :pending
      end
    end

    # A ticket matched against a window: fully inside, partially covered,
    # or pending the roster. A pending ticket matches only while its kept
    # local (face-value) range meets the window; its coverage is that
    # local range, never a UTC one.
    class Match
      attr_reader :relation, :ticket, :coverage, :window

      def initialize(relation, ticket, coverage, window)
        @relation = relation
        @ticket = ticket
        @coverage = coverage
        @window = window
        freeze
      end

      def number
        ticket.number
      end

      def full?
        relation == :full
      end

      def partial?
        relation == :partial
      end

      def pending?
        relation == :pending
      end
    end

    attr_reader :roster

    def initialize(roster: Roster.new)
      @roster = roster
      @tickets = []
      # The last entry is the current edition, rebuilt as tickets are added;
      # a roster confirmation freezes it and appends a new edition.
      @editions = [build_edition]
    end

    # Registers an original ticket. Adding a ticket never merges it with
    # another one, even if both resolve to the same UTC instant.
    def add(number, stamp, station: nil, batch: nil)
      if ticket?(number)
        raise ArgumentError, "duplicate ticket: #{number.inspect}"
      end

      @tickets << Ticket.new(number, stamp, station: station, batch: batch)
      refresh_current
      self
    end

    # Confirms (or corrects) the offset of a station and batch and opens
    # a new edition. Tickets outside that station and batch keep their
    # UTC ranges; explicit-offset tickets are never affected.
    def confirm_offset(station, batch, offset)
      revision = @roster.confirm(station, batch, offset)
      @editions << build_edition
      revision
    end

    def tickets
      @tickets.dup
    end

    def find_ticket(number)
      @tickets.find { |ticket| ticket.number == number }
    end

    def ticket?(number)
      !find_ticket(number).nil?
    end

    def editions
      @editions.dup
    end

    # One frozen edition (the latest by default), as an array of Editions.
    def edition(revision = -1)
      @editions.fetch(revision)
    end

    def revision_count
      @editions.size
    end

    # Old inspection book: tickets by the local date written on the stamp,
    # independent of offsets, roster entries and editions.
    def on_local_date(date)
      date = coerce_date(date)
      @tickets.select { |ticket| ticket.written_date == date }
    end

    def local_day_numbers(date)
      on_local_date(date).map(&:number)
    end

    # Finds tickets by their original written literal (verbatim, so the
    # T24 spelling and its normalized next-day midnight stay distinct).
    def with_original(string)
      @tickets.select { |ticket|
        if ticket.source
          ticket.source == string
        else
          ticket.stamp.eql?(EDTF.parse!(string))
        end
      }
    end

    # New UTC book: matches against a half-open Window in one edition.
    def query(window, revision: -1)
      window = coerce_window(window)
      matches = edition(revision).filter_map { |entry| match(entry, window) }
      matches.sort_by { |entry|
        entry.pending? ? [1, 0, entry.number] : [0, entry.coverage.first, entry.number]
      }
    end

    def query_groups(window, revision: -1)
      matches = query(window, revision: revision)
      %i[full partial pending].to_h { |relation|
        [relation, matches.select { |match| match.relation == relation }]
      }
    end

    # The edition history of one ticket: [revision, Edition] pairs, so the
    # actual compared bounds of every edition can be inspected.
    def ticket_editions(number)
      @editions.each_with_index.filter_map { |snapshot, revision|
        entry = snapshot.find { |edition| edition.ticket.number == number }
        [revision, entry] if entry
      }
    end

    private

    def build_edition
      revision = @roster.revisions.size
      @tickets.map { |ticket| Edition.new(ticket, revision, @roster) }.freeze
    end

    def refresh_current
      @editions[-1] = build_edition
    end

    def match(entry, window)
      if entry.pending?
        local = entry.local_coverage
        return unless window.overlap?(local.first, local.last)

        return Match.new(:pending, entry.ticket, local, window)
      end

      coverage = entry.utc_coverage
      relation = if window.contain?(coverage.first, coverage.last)
                   :full
                 elsif window.overlap?(coverage.first, coverage.last)
                   :partial
                 end
      Match.new(relation, entry.ticket, coverage, window) if relation
    end

    def coerce_window(window)
      return window if window.is_a?(Window)

      raise ArgumentError, "not a window: #{window.inspect}"
    end

    def coerce_date(date)
      case date
      when ::Date
        date
      when String
        ::Date.iso8601(date)
      else
        raise ArgumentError, "invalid date: #{date.inspect}"
      end
    end
  end
end
