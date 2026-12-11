# frozen_string_literal: true

# A half-open byte range `[start, finish)` - `start` is inclusive, `finish` is exclusive.
# Ranges are expressed in the coordinates of the logical reopened document, which is the
# concatenation of the source block plaintexts ordered by their original block numbers.
#
# Ranges may overlap, repeat or appear in any order. A range where `start == finish` is
# an empty range and contributes no bytes.
class ZipKit::RangeArchive::ByteRange
  # @return [Integer] inclusive start offset
  attr_reader :start

  # @return [Integer] exclusive finish offset
  attr_reader :finish

  # @param start [Integer] inclusive start offset, must be non-negative
  # @param finish [Integer] exclusive finish offset, must not be smaller than `start`
  def initialize(start, finish)
    unless start.is_a?(Integer) && start >= 0
      raise ZipKit::RangeArchive::InvalidRange, "range start must be non-negative, was #{start}"
    end
    unless finish.is_a?(Integer)
      raise ZipKit::RangeArchive::InvalidRange, "range finish must be an Integer, was #{finish.inspect}"
    end
    raise ZipKit::RangeArchive::InvalidRange, "range finish (#{finish}) precedes start (#{start})" if finish < start

    @start = start
    @finish = finish
  end

  # @return [Integer] number of bytes covered by the range
  def length
    @finish - @start
  end

  # @return [Boolean] whether the range covers no bytes
  def empty?
    length.zero?
  end

  # @param other [ByteRange]
  # @return [Boolean]
  def ==(other)
    other.is_a?(self.class) && other.start == @start && other.finish == @finish
  end
  alias_method :eql?, :==

  def hash
    [self.class, @start, @finish].hash
  end

  # @return [Array(Integer, Integer)] the `[start, finish]` pair
  def to_a
    [@start, @finish]
  end

  def inspect
    "[#{@start},#{@finish})"
  end
end
