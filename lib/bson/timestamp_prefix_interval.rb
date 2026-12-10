# frozen_string_literal: true

module BSON
  # Closed ranges of Timestamp values in native order.
  #
  # A Timestamp value is seconds * 2**32 + increment. Both components are
  # unsigned 32-bit integers, which matches the historical comparison and
  # binary read/write behavior.
  module TimestampPrefixInterval
    # The largest seconds or increment value.
    COMPONENT_MAX = 0xffff_ffff

    # The largest complete Timestamp value.
    MAX = 0xffff_ffff * 0x1_0000_0000 + 0xffff_ffff

    # The smallest complete Timestamp value.
    LO = 0

    # An alias used by callers that think in terms of the upper bound.
    HI = MAX

    # The size of one seconds block.
    BLOCK = 0x1_0000_0000

    # A closed interval of Timestamp values.
    class Interval
      # @return [ Integer ] The inclusive lower bound.
      attr_reader :low

      # @return [ Integer ] The inclusive upper bound.
      attr_reader :high

      def initialize(low, high)
        if low > high
          raise ArgumentError, 'interval begins after it ends'
        end

        @low = low
        @high = high
        freeze
      end

      # @return [ Integer ] The number of values in the interval.
      def count
        high - low + 1
      end

      # Whether the interval contains the value.
      #
      # @param [ Integer ] value The value.
      # @return [ true, false ] Whether the value is inside.
      def include?(value)
        value >= low && value <= high
      end

      # The number of values in the interval that are congruent to residue
      # modulo modulus.
      #
      # @param [ Integer ] residue The residue.
      # @param [ Integer ] modulus The modulus.
      # @return [ Integer ] The count.
      def count_congruent(residue, modulus)
        low_residue = residue % modulus
        first = first_at_least(low_residue, modulus)
        return 0 if first.nil? || first > high

        (high - first) / modulus + 1
      end

      # The smallest value in the interval congruent to residue modulo
      # modulus, or nil.
      #
      # @param [ Integer ] residue The residue.
      # @param [ Integer ] modulus The modulus.
      # @return [ Integer, nil ] The value.
      def first_congruent(residue, modulus)
        low_residue = residue % modulus
        first = first_at_least(low_residue, modulus)
        return nil if first.nil? || first > high

        first
      end

      # @return [ Array<Integer> ] The bounds.
      def to_a
        [low, high]
      end

      # @param [ Object ] other Another interval.
      # @return [ true, false ] Whether the bounds match.
      def ==(other)
        other.is_a?(Interval) && low == other.low && high == other.high
      end
      alias_method :eql?, :==

      # @return [ Integer ] The hash code.
      def hash
        [self.class, low, high].hash
      end

      # @return [ String ] A readable representation.
      def inspect
        "#<interval #{low}..#{high}>"
      end

      private

      def first_at_least(residue, modulus)
        remainder = low % modulus
        if remainder <= residue
          low + (residue - remainder)
        else
          low + (modulus - remainder) + residue
        end
      end
    end

    module_function

    # The union of intervals, normalized to disjoint closed intervals in
    # ascending order.
    #
    # @param [ Array<Interval> ] intervals The intervals.
    # @return [ Array<Interval> ] The union.
    def union(intervals)
      return [] if intervals.nil? || intervals.empty?

      sorted = intervals.sort_by(&:low)
      result = []
      sorted.each do |interval|
        last = result.last
        if last && interval.low <= last.high + 1
          high = [interval.high, last.high].max
          result[-1] = Interval.new(last.low, high)
        else
          result << Interval.new(interval.low, interval.high)
        end
      end
      result
    end

    # The set difference of two unions of intervals.
    #
    # @param [ Array<Interval> ] base The source set.
    # @param [ Array<Interval> ] cuts The set to remove.
    # @return [ Array<Interval> ] The remaining intervals.
    def subtract(base, cuts)
      remaining = base.map { |interval| Interval.new(interval.low, interval.high) }
      cuts.each do |cut|
        next_remaining = []
        remaining.each do |interval|
          if cut.high < interval.low || cut.low > interval.high
            next_remaining << interval
            next
          end
          if cut.low > interval.low
            next_remaining << Interval.new(interval.low, cut.low - 1)
          end
          if cut.high < interval.high
            next_remaining << Interval.new(cut.high + 1, interval.high)
          end
        end
        remaining = next_remaining
      end
      remaining
    end

    # The complement of a set of intervals within the Timestamp space.
    #
    # @param [ Array<Interval> ] intervals The source set.
    # @return [ Array<Interval> ] The complement.
    def complement(intervals)
      subtract([Interval.new(0, MAX)], intervals)
    end
  end
end
