module Rover
  module Corrections
    # Sorted, normalized, half-open ranges of integer row numbers.
    # A repeated key with tens of thousands of rows per side stays a
    # handful of ranges here instead of an array of row numbers.
    class IntervalSet
      include Enumerable

      def self.empty
        new([])
      end

      def self.all(size)
        new(size.positive? ? [[0, size]] : [])
      end

      def self.single(row)
        new([[row, row + 1]])
      end

      def self.from(value)
        case value
        when IntervalSet
          value
        when Integer
          single(value)
        when Range
          new([[value.first, value.last + 1]])
        when Array
          new(value.map { |v| v.is_a?(Range) ? [v.first, v.last + 1] : [v, v + 1] })
        else
          raise ArgumentError, "Cannot build intervals from #{value.class}"
        end
      end

      def initialize(ranges = [])
        @ranges = normalize(ranges)
      end

      attr_reader :ranges

      def each
        return enum_for(:each) unless block_given?

        @ranges.each do |a, b|
          (a...b).each { |i| yield i }
        end
      end

      def empty?
        @ranges.empty?
      end

      def size
        @ranges.sum { |a, b| b - a }
      end
      alias_method :count, :size

      def include?(value)
        @ranges.any? { |a, b| value >= a && value < b }
      end

      def min
        @ranges.first&.first
      end

      def max
        @ranges.last&.last
      end

      def intersect(other)
        a, b = @ranges, other.ranges
        result = []
        i = j = 0
        while i < a.size && j < b.size
          lo = [a[i][0], b[j][0]].max
          hi = [a[i][1], b[j][1]].min
          result << [lo, hi] if lo < hi
          if a[i][1] < b[j][1]
            i += 1
          elsif b[j][1] < a[i][1]
            j += 1
          else
            i += 1
            j += 1
          end
        end
        IntervalSet.new(result)
      end

      def union(other)
        IntervalSet.new(@ranges + other.ranges)
      end

      def subtract(other)
        result = []
        @ranges.each do |a, b|
          cursor = a
          other.ranges.each do |c, d|
            next if d <= cursor
            break if c >= b

            result << [cursor, c] if cursor < c
            cursor = d
            break if cursor >= b
          end
          result << [cursor, b] if cursor < b
        end
        IntervalSet.new(result)
      end

      def ==(other)
        other.is_a?(IntervalSet) && @ranges == other.ranges
      end
      alias_method :eql?, :==

      def hash
        @ranges.hash
      end

      # "3,10-20" form for receipts and audit output.
      def to_s
        @ranges.map { |a, b| b - a == 1 ? a.to_s : "#{a}-#{b - 1}" }.join(",")
      end

      def inspect
        "#<IntervalSet #{to_s.inspect}>"
      end

      private

      def normalize(ranges)
        cleaned = ranges.filter_map do |a, b|
          a = Integer(a)
          b = Integer(b)
          [a, b] if b > a
        end.sort
        cleaned.each_with_object([]) do |(a, b), acc|
          if acc.any? && a <= acc[-1][1]
            acc[-1][1] = [acc[-1][1], b].max
          else
            acc << [a, b]
          end
        end
      end
    end
  end
end
