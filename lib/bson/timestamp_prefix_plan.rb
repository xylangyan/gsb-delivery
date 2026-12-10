# frozen_string_literal: true

module BSON
  # A signed set of Timestamp prefixes.
  #
  # Every ticket is a prefix of the eight-byte on-the-wire Timestamp
  # encoding. The plan is an exact cover: every permitted Timestamp is
  # covered by exactly one ticket, and no forbidden Timestamp is covered.
  # Prefixes that were signed earlier are retained byte for byte.
  #
  # Large plans are stored as contiguous runs of tickets rather than as
  # materialized prefix lists, so a plan with 2^32 tickets stays small and a
  # ticket can be looked up in logarithmic time.
  class TimestampPrefixPlan
    include Enumerable

    # Raised when a signed prefix overlaps another signed prefix or covers a
    # Timestamp that is not permitted.
    class ConflictError < Error
    end

    # Raised when materializing every ticket would be unreasonable.
    class TooLargeError < Error
    end

    # Raised when the planner cannot represent the request compactly.
    class PlanningError < Error
    end

    # The largest number of tickets returned by #tickets or #prefixes.
    ENUMERATION_LIMIT = 1_000_000

    # One ticket or one contiguous run of tickets in byte order.
    #
    # A run keeps a fixed prefix template and varies a contiguous span of
    # bytes with a counter. The counter value at the first span byte is the
    # least significant byte, matching the little-endian BSON encoding, so
    # increasing ticket numbers also increase the raw prefix bytes.
    class Segment
      # @return [ Integer ] The number of bytes in each ticket prefix.
      attr_reader :length

      # @return [ Integer, nil ] The first counter byte position.
      attr_reader :span_start

      # @return [ Integer, nil ] The last counter byte position.
      attr_reader :span_end

      # @return [ Integer ] The counter value of the first ticket.
      attr_reader :base

      # @return [ Integer ] The number of tickets in this segment.
      attr_reader :count

      # @return [ Integer, nil ] The one-based number of the first ticket.
      attr_accessor :ticket_start

      # @return [ true, false ] Whether this segment is a prior signature.
      attr_reader :signed

      # @return [ Object, nil ] The prior signature's batch number.
      attr_reader :label

      def initialize(length, template, span_start, span_end, base, count,
                     signed: false, label: nil)
        @length = length
        @template = template.byteslice(0, length)
        @span_start = span_start
        @span_end = span_end
        @base = base
        @count = count
        @signed = signed
        @label = label
        @ticket_start = nil

        if @template.bytesize != length
          raise ArgumentError, 'template does not match the prefix length'
        end
        if length < 0 || length > TimestampPrefix::LENGTH
          raise ArgumentError, 'a segment ticket has zero to eight bytes'
        end
        if span_start.nil?
          if span_end
            raise ArgumentError, 'span end without span start'
          end
          unless count == 1
            raise ArgumentError, 'a segment without a span must have one ticket'
          end
        else
          unless span_end && span_start <= span_end
            raise ArgumentError, 'invalid counter span'
          end

          span_length = span_end - span_start + 1
          capacity = 256**span_length
          if base < 0 || base + count > capacity
            raise ArgumentError, 'ticket counter does not fit in the span'
          end
        end
      end

      # @return [ true, false ] Whether the segment holds a contiguous run.
      def run?
        !@span_start.nil?
      end

      # @return [ true, false ] Whether the segment is a prior signature.
      def signed?
        @signed
      end

      # @return [ Integer, nil ] The one-based number of the last ticket.
      def last_ticket_number
        ticket_start && ticket_start + count - 1
      end

      # The prefix of a ticket in this segment.
      #
      # @param [ Integer ] index The zero-based position in the segment.
      #
      # @return [ TimestampPrefix ] The prefix.
      def prefix_at(index)
        unless index >= 0 && index < count
          raise RangeError, 'ticket index is outside the segment'
        end

        bytes = @template.dup
        if run?
          value = base + index
          position = span_start
          divisor = 256**(span_end - span_start)
          while position <= span_end
            bytes.setbyte(position, (value / divisor) % 256)
            divisor /= 256
            position += 1
          end
        end
        TimestampPrefix.new(bytes)
      end
      # @return [ TimestampPrefix ] The first prefix in the segment.
      def first_prefix
        prefix_at(0)
      end

      # @return [ TimestampPrefix ] The last prefix in the segment.
      def last_prefix
        prefix_at(count - 1)
      end

      # The position of a ticket prefix within the segment, or nil when the
      # prefix is not one of this segment's tickets.
      #
      # @param [ TimestampPrefix ] prefix The prefix.
      #
      # @return [ Integer, nil ] The zero-based position.
      def index_of(prefix)
        return nil unless prefix.length == length

        bytes = prefix.bytes
        0.upto(length - 1) do |position|
          next if run? && position >= span_start && position <= span_end
          return nil unless bytes.getbyte(position) == @template.getbyte(position)
        end

        return 0 unless run?

        value = counter_value(bytes)
        index = value - base
        index >= 0 && index < count ? index : nil
      end

      # The position of the ticket covering a complete Timestamp encoding,
      # or nil when this segment does not cover it.
      #
      # @param [ String ] timestamp_bytes The eight encoded bytes.
      #
      # @return [ Integer, nil ] The zero-based position.
      def index_for_timestamp(timestamp_bytes)
        unless timestamp_bytes.bytesize == TimestampPrefix::LENGTH
          raise ArgumentError, 'expected an eight-byte Timestamp encoding'
        end

        per_ticket = ticket_for_bytes(timestamp_bytes)
        return nil unless per_ticket

        index_of(per_ticket)
      end

      # The part of an encoded Timestamp that this segment's ticket names.
      #
      # @param [ String ] timestamp_bytes The eight encoded bytes.
      #
      # @return [ TimestampPrefix, nil ] The covered prefix or nil.
      def ticket_for_bytes(timestamp_bytes)
        0.upto(length - 1) do |position|
          next if run? && position >= span_start && position <= span_end
          return nil unless timestamp_bytes.getbyte(position) == @template.getbyte(position)
        end

        TimestampPrefix.new(timestamp_bytes.byteslice(0, length))
      end

      # @param [ Object ] other Another segment.
      # @return [ Integer ] The byte-order comparison of the first prefixes.
      def <=>(other)
        first_prefix <=> other.first_prefix
      end

      # @return [ Hash ] The serializable representation.
      def to_h
        {
          'length' => length,
          'template' => @template.unpack('C*'),
          'span_start' => span_start,
          'span_end' => span_end,
          'base' => base,
          'count' => count,
          'ticket_start' => ticket_start,
          'signed' => signed?,
          'label' => label,
        }
      end

      # @param [ Hash ] hash The serialized representation.
      # @return [ Segment ] The segment.
      def self.from_h(hash)
        segment = new(
          hash.fetch('length'),
          hash.fetch('template').pack('C*'),
          hash['span_start'],
          hash['span_end'],
          hash.fetch('base', 0),
          hash.fetch('count'),
          signed: hash.fetch('signed', false),
          label: hash['label'],
        )
        segment.ticket_start = hash['ticket_start']
        segment
      end

      # @return [ String ] A readable representation.
      def inspect
        "#<BSON::TimestampPrefixPlan::Segment tickets #{ticket_start}.." \
          "#{last_ticket_number} length #{length}>"
      end

      private

      # The counter value of the span bytes in the given byte string.
      #
      # @param [ String ] bytes The byte string.
      # @return [ Integer ] The counter value.
      def counter_value(bytes)
        value = 0
        span_start.upto(span_end) do |position|
          value = value * 256 + bytes.getbyte(position)
        end
        value
      end
    end

    # A ticket in a plan.
    class Ticket
      # @return [ Integer ] The one-based ticket number.
      attr_reader :number

      # @return [ TimestampPrefix ] The signed prefix.
      attr_reader :prefix

      # @return [ true, false ] Whether the ticket was signed previously.
      attr_reader :previously_signed
      alias_method :previously_signed?, :previously_signed

      # @return [ Object, nil ] The prior signature's batch number.
      attr_reader :label
      alias_method :batch, :label

      def initialize(number, prefix, previously_signed = false, label = nil)
        @number = number
        @prefix = prefix
        @previously_signed = previously_signed
        @label = label
        freeze
      end

      # @return [ String ] The prefix bytes as hexadecimal.
      def to_hex(separator = '')
        prefix.to_hex(separator)
      end

      # @return [ Timestamp, nil ] The Timestamp when the prefix is complete.
      def timestamp
        prefix.to_timestamp if prefix.complete?
      end

      # @return [ Integer, nil ] The seconds of a complete prefix.
      def seconds
        prefix.seconds if prefix.complete?
      end

      # @return [ Integer, nil ] The increment of a complete prefix.
      def increment
        prefix.increment if prefix.complete?
      end

      # @return [ String ] A readable representation.
      def inspect
        "#<BSON::TimestampPrefixPlan::Ticket #{number} " \
          "#{prefix.empty? ? '(all)' : to_hex(' ')}>"
      end

      alias_method :ticket_number, :number
      alias_method :bytes, :prefix
    end

    # @return [ Array<Segment> ] The segments in byte order.
    attr_reader :segments

    # @return [ Integer ] The total number of tickets.
    attr_reader :ticket_count

    # Builds a plan.
    #
    # @param [ Array<Array<Timestamp>>, :all, nil ] permitted The permitted
    #   intervals. Each interval includes both ends and is expressed as
    #   [first, last] in native Timestamp order.
    # @param [ Array<Object> ] signed Prefixes that must be retained. Each
    #   entry may be a TimestampPrefix, a hexadecimal String, a byte Array,
    #   [batch_number, prefix], or { 'prefix' => p, 'batch' => b }.
    # @param [ Array<Array<Timestamp>>, nil ] revoked Intervals to withdraw.
    # @param [ Integer, nil ] limit An optional maximum ticket count.
    #
    # @return [ TimestampPrefixPlan ] The plan.
    def self.build(permitted = [], signed = nil, revoked: nil, limit: nil)
      new(Planner.new(permitted, signed, revoked: revoked, limit: limit).segments)
    end

    # Keyword entry point.
    #
    # @see .build
    def self.issue(permitted: [], signed: [], revoked: [], limit: nil)
      build(permitted, signed, revoked: revoked, limit: limit)
    end

    # @param [ Array<Segment> ] segments The segments.
    def initialize(segments)
      @segments = segments.sort
      number = 1
      @segments.each do |segment|
        segment.ticket_start = number
        number += segment.count
      end
      @ticket_count = number - 1
      @segments.freeze
      freeze
    end

    # Rebuilds a plan from serialized segments or a receipt.
    #
    # @param [ Array<Hash>, TimestampPrefixReceipt ] value The serialized form.
    # @return [ TimestampPrefixPlan ] The plan.
    def self.from_a(value)
      if value.is_a?(TimestampPrefixReceipt)
        return new(value.segments.map { |segment| segment })
      end

      new(value.map { |hash| Segment.from_h(hash) })
    end

    class << self
      alias_method :from_h, :from_a
      alias_method :load, :from_a
    end

    # Yields every ticket in byte order.
    #
    # @yieldparam [ Ticket ] ticket The ticket.
    # @return [ Enumerator, self ] The tickets.
    def each
      return to_enum(:each) unless block_given?

      segments.each do |segment|
        segment.count.times do |index|
          yield Ticket.new(segment.ticket_start + index,
                           segment.prefix_at(index),
                           segment.signed?, segment.label)
        end
      end
      self
    end

    # Yields every prefix in byte order.
    #
    # @return [ Enumerator, self ] The prefixes.
    def each_prefix
      return to_enum(:each_prefix) unless block_given?

      segments.each do |segment|
        segment.count.times do |index|
          yield segment.prefix_at(index)
        end
      end
      self
    end

    # Materializes every ticket. Refuses plans above ENUMERATION_LIMIT.
    #
    # @return [ Array<Ticket> ] The tickets.
    def tickets
      check_enumeration!
      to_enum(:each).to_a
    end
    alias_method :to_tickets, :tickets

    # Materializes every prefix. Refuses plans above ENUMERATION_LIMIT.
    #
    # @return [ Array<TimestampPrefix> ] The prefixes.
    def prefixes
      check_enumeration!
      each_prefix.to_a
    end
    alias_method :prefix_hexes, :prefixes

    # The ticket with the given number.
    #
    # @param [ Integer ] number The one-based ticket number.
    # @return [ Ticket, nil ] The ticket, or nil when out of range.
    def ticket(number)
      unless number.is_a?(::Integer) && number >= 1 && number <= ticket_count
        return nil
      end

      segment = segment_at(number)
      offset = number - segment.ticket_start
      Ticket.new(number, segment.prefix_at(offset), segment.signed?,
                 segment.label)
    end
    alias_method :ticket_at, :ticket
    alias_method :at, :ticket
    alias_method :[], :ticket

    # The prefix of the ticket with the given number.
    #
    # @param [ Integer ] number The one-based ticket number.
    # @return [ TimestampPrefix, nil ] The prefix.
    def prefix_at(number)
      current = ticket(number)
      current && current.prefix
    end

    # The native Timestamp of a complete prefix ticket.
    #
    # @param [ Integer ] number The one-based ticket number.
    # @return [ Timestamp, nil ] The timestamp, or nil for an incomplete
    #   prefix.
    def timestamp(number)
      current = ticket(number)
      current && current.timestamp
    end
    alias_method :timestamp_at, :timestamp

    # The ticket whose prefix covers the given Timestamp.
    #
    # @param [ Timestamp ] timestamp The timestamp.
    # @return [ Ticket, nil ] The covering ticket, or nil when the Timestamp
    #   is not permitted.
    def ticket_for(timestamp)
      unless timestamp.is_a?(Timestamp)
        raise ArgumentError, 'expected a BSON::Timestamp'
      end

      bytes = timestamp.to_bson.to_s
      candidate = segment_for_bytes(bytes)
      return nil unless candidate

      index = candidate.index_for_timestamp(bytes)
      return nil unless index

      Ticket.new(candidate.ticket_start + index,
                 candidate.prefix_at(index),
                 candidate.signed?, candidate.label)
    end
    alias_method :cover_for, :ticket_for
    alias_method :ticket_covering, :ticket_for

    # The covering ticket for a seconds/increment pair.
    #
    # @param [ Integer ] seconds The seconds.
    # @param [ Integer ] increment The increment.
    # @return [ Ticket, nil ] The covering ticket.
    def ticket_for_parts(seconds, increment)
      ticket_for(Timestamp.new(seconds, increment))
    end
    alias_method :cover_for_parts, :ticket_for_parts

    # Whether the plan permits the timestamp.
    #
    # @param [ Timestamp ] timestamp The timestamp.
    # @return [ true, false ] Whether the Timestamp is covered.
    def include?(timestamp)
      !ticket_for(timestamp).nil?
    end
    alias_method :covers?, :include?
    alias_method :cover?, :include?

    # The ticket whose prefix is exactly the given prefix.
    #
    # @param [ TimestampPrefix, String, Array<Integer> ] prefix The prefix.
    # @return [ Ticket, nil ] The ticket, or nil when the prefix is not a
    #   ticket.
    def ticket_for_prefix(prefix)
      prefix = coerce_prefix(prefix)
      candidate = segment_for_prefix(prefix)
      return nil unless candidate

      index = candidate.index_of(prefix)
      return nil unless index

      Ticket.new(candidate.ticket_start + index,
                 candidate.prefix_at(index),
                 candidate.signed?, candidate.label)
    end
    alias_method :rank, :ticket_for_prefix
    alias_method :ticket_number_for, :ticket_for_prefix

    # The first ticket in byte order.
    #
    # @return [ Ticket, nil ] The ticket.
    def first
      ticket(1)
    end

    # The last ticket in byte order.
    #
    # @return [ Ticket, nil ] The ticket.
    def last
      ticket(ticket_count)
    end

    # The number of complete Timestamps covered by the plan.
    #
    # @return [ Integer ] The cardinality.
    def cardinality
      @ticket_count
    end
    alias_method :total, :cardinality
    alias_method :size, :cardinality

    # A compact receipt for the plan.
    #
    # @return [ TimestampPrefixReceipt ] The receipt.
    def receipt
      TimestampPrefixReceipt.new(segments)
    end

    # @return [ Array<Hash> ] The serialized segments.
    def to_a
      segments.map(&:to_h)
    end
    alias_method :to_h, :to_a

    # @param [ Object ] other Another plan.
    # @return [ true, false ] Whether the plans are identical.
    def ==(other)
      other.is_a?(TimestampPrefixPlan) && to_a == other.to_a
    end

    # @return [ String ] A readable representation.
    def inspect
      "#<BSON::TimestampPrefixPlan #{ticket_count} tickets in " \
        "#{segments.length} segments>"
    end

    private

    def check_enumeration!
      return if ticket_count <= ENUMERATION_LIMIT

      raise TooLargeError,
            "plan has #{ticket_count} tickets; use #each or #ticket"
    end

    def segment_at(number)
      low = 0
      high = segments.length - 1
      while low <= high
        middle = (low + high) / 2
        segment = segments[middle]
        first = segment.ticket_start
        last = segment.ticket_start + segment.count - 1
        if number < first
          high = middle - 1
        elsif number > last
          low = middle + 1
        else
          return segment
        end
      end
      nil
    end

    def segment_for_bytes(bytes)
      index = rightmost_segment_starting_at_or_before(bytes)
      return nil unless index

      segment = segments[index]
      return segment if segment.length.zero?

      candidate = bytes.byteslice(0, segment.length)
      if segment.first_prefix.bytes <= candidate &&
          candidate <= segment.last_prefix.bytes
        return segment
      end

      nil
    end

    def segment_for_prefix(prefix)
      index = rightmost_segment_starting_at_or_before(prefix.bytes)
      return nil unless index

      segment = segments[index]
      return segment if segment.length.zero? && prefix.empty?
      return nil unless segment.length == prefix.length

      if segment.first_prefix.bytes <= prefix.bytes &&
          prefix.bytes <= segment.last_prefix.bytes
        return segment
      end

      nil
    end

    def rightmost_segment_starting_at_or_before(bytes)
      low = 0
      high = segments.length - 1
      found = nil
      while low <= high
        middle = (low + high) / 2
        if segments[middle].first_prefix.bytes <= bytes
          found = middle
          low = middle + 1
        else
          high = middle - 1
        end
      end
      found
    end

    def coerce_prefix(value)
      TimestampPrefix.coerce(value)
    end

    # Computes the minimal exact cover for the permissions.
    class Planner
      # @return [ Array<Segment> ] The segments.
      attr_reader :segments

      def initialize(permitted, signed, revoked: nil, limit: nil)
        @limit = limit
        @intervals = normalize_permitted(permitted, revoked)
        @forbidden = TimestampPrefixInterval.complement(@intervals)
        @signed = normalize_signed(signed)
        validate_signed!
        @run_start = nil
        @run_count = 0
        @run_bytes = nil
        @run_depth = 0
        @segments = plan
        check_limit!
      end

      private

      def normalize_permitted(permitted, revoked)
        base =
          if permitted == :all || permitted.nil? ||
              (permitted.is_a?(::Array) && permitted.empty?)
            [TimestampPrefixInterval::Interval.new(0, TimestampPrefixInterval::MAX)]
          else
            TimestampPrefixInterval.union(parse_intervals(permitted))
          end

        unless revoked.nil? || revoked == []
          base = TimestampPrefixInterval.subtract(
            base, TimestampPrefixInterval.union(parse_intervals(revoked))
          )
        end

        base
      end

      def parse_intervals(value)
        if value.is_a?(Timestamp)
          return [interval_for(value, value)]
        end
        if value.is_a?(::Array) && value.length == 2 &&
            value.all? { |entry| entry.is_a?(Timestamp) }
          return [interval_for(value[0], value[1])]
        end
        unless value.is_a?(::Array)
          raise ArgumentError, 'intervals must be an Array'
        end

        value.map do |pair|
          unless pair.is_a?(::Array) && pair.length == 2
            raise ArgumentError, 'each interval must be a [first, last] pair'
          end

          interval_for(pair[0], pair[1])
        end
      end

      def interval_for(first, last)
        unless first.is_a?(Timestamp) && last.is_a?(Timestamp)
          raise ArgumentError, 'interval ends must be BSON::Timestamps'
        end

        low = timestamp_value(first)
        high = timestamp_value(last)
        if low > high
          raise ArgumentError, 'interval begins after it ends'
        end

        TimestampPrefixInterval::Interval.new(low, high)
      end

      def timestamp_value(timestamp)
        check_component!(timestamp.seconds, 'seconds')
        check_component!(timestamp.increment, 'increment')
        timestamp.seconds * TimestampPrefixInterval::BLOCK + timestamp.increment
      end

      def check_component!(value, name)
        unless value.is_a?(::Integer) && value >= 0 &&
            value <= TimestampPrefixInterval::COMPONENT_MAX
          raise RangeError, "#{name} must be an unsigned 32-bit integer"
        end
      end

      # A previously signed prefix together with its batch number.
      SignedPrefix = ::Struct.new(:prefix, :label) do
        def hex
          prefix.to_hex(' ')
        end
      end

      def normalize_signed(signed)
        return [] if signed.nil?

        entries = signed
        entries = [entries] unless entries.is_a?(::Array)
        result = []
        entries.each_with_index do |entry, index|
          next if entry.nil?

          label, prefix = split_signed_entry(entry, index + 1)
          result << SignedPrefix.new(coerce_prefix(prefix), label)
        end
        result.sort_by { |item| item.prefix.bytes }
      end

      def split_signed_entry(entry, default_label)
        if entry.is_a?(::Hash)
          prefix = entry[:prefix] || entry['prefix']
          label = entry[:batch] || entry['batch'] ||
                  entry[:label] || entry['label'] || default_label
          [label, prefix]
        elsif entry.is_a?(::Array) && entry.length == 2 &&
            !(entry[0].is_a?(::Integer) && entry[1].is_a?(::Integer))
          [entry[0], entry[1]]
        else
          [default_label, entry]
        end
      end

      def coerce_prefix(value)
        if value.is_a?(::String)
          cleaned = value.gsub(/[^0-9a-fA-F]/, '')
          if value.length > 0 && cleaned.length == value.length &&
              value.length.even? && value.length <= 16
            return TimestampPrefix.parse(value)
          end
        end
        TimestampPrefix.coerce(value)
      end

      def validate_signed!
        @signed.each_cons(2) do |first, second|
          if first.prefix.overlaps?(second.prefix)
            raise ConflictError,
                  "signed prefixes overlap: batch #{first.label} " \
                  "(#{first.hex}) and batch #{second.label} " \
                  "(#{second.hex})"
          end
        end

        @signed.each do |item|
          next if fully_permitted?(item.prefix)

          forbidden = first_forbidden(item.prefix)
          raise ConflictError,
                "signed prefix batch #{item.label} (#{item.hex}) covers " \
                "forbidden #{describe_timestamp(forbidden)}"
        end
      end

      def describe_timestamp(value)
        seconds, increment = value.divmod(TimestampPrefixInterval::BLOCK)
        "Timestamp(seconds=#{seconds}, increment=#{increment})"
      end

      def plan
        if @intervals.empty?
          if @signed.empty?
            return []
          end

          return @signed.map do |item|
            Segment.new(item.prefix.length, item.prefix.bytes, nil, nil, 0, 1,
                        signed: true, label: item.label)
          end
        end

        if @signed.empty? && full_space?(@intervals)
          return [empty_ticket]
        end

        if @signed.empty? && aligned_seconds_blocks?(@intervals) &&
            aligned_blocks_avoid_signed?
          return seconds_block_segments
        end

        if @signed.empty? && small_enough?
          return enumerate_segments
        end

        @emitted = []
        visit(EMPTY_BYTES, 0)
        finish_emitted
      end

      def aligned_blocks_avoid_signed?
        return true if @signed.empty?

        @intervals.none? do |interval|
          first_second = interval.low / TimestampPrefixInterval::BLOCK
          last_second = interval.high / TimestampPrefixInterval::BLOCK
          @signed.any? do |item|
            item.prefix.complete? &&
              item.prefix.seconds >= first_second &&
              item.prefix.seconds <= last_second
          end
        end
      end

      # The cardinality below which exact enumeration is preferable to the
      # trie traversal.
      ENUMERATION_THRESHOLD = 200_000

      def small_enough?
        total = @intervals.inject(0) { |sum, interval| sum + interval.count }
        total <= ENUMERATION_THRESHOLD
      end

      def enumerate_segments
        coordinates = []
        block = TimestampPrefixInterval::BLOCK
        @intervals.each do |interval|
          value = interval.low
          while value <= interval.high
            seconds, increment = value.divmod(block)
            coordinates << [increment, seconds]
            value += 1
          end
        end
        bytes = coordinates.map { |increment, seconds| [increment, seconds].pack('V2') }
        segments = []
        index = 0
        while index < bytes.length
          segment = run_from(bytes, index)
          if segment
            segments << segment
            index += segment.count
          else
            segments << single(bytes[index])
            index += 1
          end
        end
        segments
      end

      # Builds a run when the next several prefixes differ only in one
      # contiguous span and that span advances by a constant big-endian step.
      # The candidate is verified independently before it is accepted, so a
      # run can never silently drop or add a ticket.
      def run_from(bytes, start)
        remaining = bytes.length - start
        return nil if remaining < 2

        first = bytes[start]
        second = bytes[start + 1]
        span = differing_span(first, second)
        return nil unless span

        step = bytes_in_span(second, span) - bytes_in_span(first, span)
        return nil if step <= 0

        base = bytes_in_span(first, span)
        longest = 2
        while longest < remaining
          candidate = candidate_prefix(first, span, base + step * longest)
          break unless candidate
          break unless bytes[start + longest] == candidate

          longest += 1
        end

        template = first.dup
        Segment.new(TimestampPrefix::LENGTH, template, span[0], span[1], base,
                    longest)
      end

      def candidate_prefix(template, span, value)
        candidate = template.dup
        position = span[1]
        divisor = 1
        while position >= span[0]
          candidate.setbyte(position, (value / divisor) % 256)
          divisor *= 256
          position -= 1
        end
        candidate
      end

      def differing_span(left, right)
        first = nil
        last = nil
        0.upto(TimestampPrefix::LENGTH - 1) do |position|
          if left.getbyte(position) != right.getbyte(position)
            first ||= position
            last = position
          end
        end
        return nil unless first

        [first, last]
      end

      def bytes_in_span(string, span)
        value = 0
        span[0].upto(span[1]) do |position|
          value = value * 256 + string.getbyte(position)
        end
        value
      end

      def same_outside_span?(string, template, span)
        0.upto(TimestampPrefix::LENGTH - 1) do |position|
          next if position >= span[0] && position <= span[1]

          return false unless string.getbyte(position) == template.getbyte(position)
        end
        true
      end

      def finish_emitted
        @emitted.sort
      end

      EMPTY_BYTES = ''.dup.force_encoding(::Encoding::BINARY).freeze

      def full_space?(intervals)
        intervals.length == 1 && intervals[0].low == 0 &&
          intervals[0].high == TimestampPrefixInterval::MAX
      end

      def aligned_seconds_blocks?(intervals)
        return false if intervals.empty?

        intervals.all? do |interval|
          interval.low % TimestampPrefixInterval::BLOCK == 0 &&
            interval.count % TimestampPrefixInterval::BLOCK == 0
        end
      end

      def seconds_block_segments
        result = []
        block = TimestampPrefixInterval::BLOCK
        @intervals.each do |interval|
          first_second = interval.low / block
          last_second = interval.high / block
          second = first_second
          while second <= last_second
            group_first = second
            group_last = [(second | 0xff), last_second].min
            seconds_high = group_first >> 8
            prefix = [0, 0, 0, 0, group_first & 0xff].pack('C*') +
                     [seconds_high].pack('V').byteslice(0, 3)
            result << Segment.new(8, prefix, 0, 3, 0, block)
            second = group_last + 1
          end
        end
        result
      end

      def empty_ticket
        Segment.new(0, EMPTY_BYTES.dup, nil, nil, 0, 1)
      end
      def visit(prefix_bytes, depth)
        if (item = signed_exact(prefix_bytes))
          emit_segment(Segment.new(item.prefix.length, item.prefix.bytes,
                                   nil, nil, 0, 1, signed: true,
                                   label: item.label))
          return
        end

        if depth == TimestampPrefix::LENGTH
          return unless value_permitted?(residue(prefix_bytes))

          emit_segment(single(prefix_bytes))
          return
        end

        covered = covered_range(prefix_bytes)
        return if covered.zero? && !signed_descendant?(prefix_bytes)

        if covered == cardinality_for(depth) &&
            !signed_descendant?(prefix_bytes)
          emit_segment(single(prefix_bytes))
          return
        end

        if covered.zero?
          emit_signed_descendants(prefix_bytes)
          return
        end

        run_start = nil
        run_count = 0
        run_bytes = nil
        run_depth = depth

        flush_run = lambda do
          next if run_start.nil?

          template = run_bytes.dup
          emit_segment(Segment.new(template.bytesize, template, run_depth,
                                   run_depth, run_start, run_count))
          run_start = nil
          run_count = 0
          run_bytes = nil
        end

        0.upto(255) do |byte|
          child = prefix_bytes + [byte].pack('C')
          if (item = signed_exact(child))
            flush_run.call
            emit_segment(Segment.new(item.prefix.length, item.prefix.bytes,
                                     nil, nil, 0, 1, signed: true,
                                     label: item.label))
            next
          end

        if depth + 1 == TimestampPrefix::LENGTH
          if value_permitted?(residue(child)) || signed_exact(child)
            flush_run.call
            emit_segment(single(child))
          else
            flush_run.call
          end
          next
        end

          child_covered = covered_range(child)
          if child_covered.zero?
            flush_run.call
            if signed_descendant?(child)
              emit_signed_descendants(child)
            end
          elsif child_covered == cardinality_for(depth + 1)
            flush_run.call
            if signed_descendant?(child)
              visit(child, depth + 1)
            else
              emit_segment(single(child))
            end
          else
            flush_run.call
            visit(child, depth + 1)
          end
        end
        flush_run.call
      end

      def emit_signed_descendants(prefix_bytes)
        @signed.each do |item|
          next unless item.prefix.bytes.start_with?(prefix_bytes)
          next if item.prefix.bytes == prefix_bytes

          emit_segment(Segment.new(item.prefix.length, item.prefix.bytes,
                                   nil, nil, 0, 1, signed: true,
                                   label: item.label))
        end
      end

      def single(prefix_bytes)
        Segment.new(prefix_bytes.bytesize, prefix_bytes, nil, nil, 0, 1)
      end

      def emit_segment(segment)
        @emitted << segment
      end

      def residue(prefix_bytes)
        result = 0
        divisor = 1
        prefix_bytes.each_byte do |byte|
          result += byte * divisor
          divisor *= 256
        end
        result
      end

      def cardinality_for(depth)
        256**(TimestampPrefix::LENGTH - depth)
      end

      # The number of legal Timestamps inside the cylinder named by the
      # prefix.
      #
      # The cylinder is the arithmetic progression base, base + modulus,
      # base + 2 * modulus, ... through the last value whose first bytes are
      # the prefix. Since the permitted and forbidden intervals partition
      # the whole Timestamp space, the legal count is the cylinder's size
      # minus the forbidden points inside it. This prunes the traversal at
      # every level without scanning children.
      def covered_range(prefix_bytes)
        depth = prefix_bytes.bytesize
        modulus = 256**depth
        base = residue(prefix_bytes)
        span = cardinality_for(depth)
        high = base + (span - 1) * modulus

        subtract = 0
        @forbidden.each do |interval|
          low = [interval.low, base].max
          top = [interval.high, high].min
          next if low > top

          subtract += count_congruent_range(low, top, base, modulus)
        end

        @signed.each do |item|
          signed_bytes = item.prefix.bytes
          next if signed_bytes.bytesize <= depth
          next unless signed_bytes.start_with?(prefix_bytes)

          signed_modulus = 256**signed_bytes.bytesize
          signed_base = residue(signed_bytes)
          low = [base, TimestampPrefixInterval::LO].max
          top = [high, TimestampPrefixInterval::HI].min
          next if low > top

          subtract += count_congruent_range(low, top, signed_base,
                                            signed_modulus)
        end

        span - subtract
      end

      def count_congruent_range(low, high, base, modulus)
        first = low + (base - low) % modulus
        return 0 if first > high

        (high - first) / modulus + 1
      end

      def fully_permitted_bytes?(prefix_bytes)
        covered_range(prefix_bytes) == cardinality_for(prefix_bytes.bytesize)
      end

      def fully_permitted?(prefix)
        fully_permitted_bytes?(prefix.bytes)
      end

      def value_permitted?(value)
        return false unless @intervals.any? { |interval| interval.include?(value) }

        @forbidden.none? { |interval| interval.include?(value) }
      end

      def first_forbidden(prefix)
        modulus = 256**prefix.length
        base = residue(prefix.bytes)
        @forbidden.each do |interval|
          point = interval.first_congruent(base, modulus)
          return point if point
        end

        base
      end

      def signed_exact(bytes)
        index = signed_lower_bound(bytes)
        item = @signed[index]
        item if item && item.prefix.bytes == bytes
      end

      def signed_descendant?(bytes)
        index = signed_lower_bound(bytes)
        item = @signed[index]
        item && item.prefix.bytes != bytes &&
          item.prefix.bytes.start_with?(bytes)
      end

      def signed_lower_bound(bytes)
        low = 0
        high = @signed.length
        while low < high
          middle = (low + high) / 2
          if @signed[middle].prefix.bytes < bytes
            low = middle + 1
          else
            high = middle
          end
        end
        low
      end

      def check_limit!
        return unless @limit
        return if @segments.length <= @limit

        raise TooLargeError,
              "plan needs #{@segments.length} segments; limit is #{@limit}"
      end
    end
  end
end
