# frozen_string_literal: true

# One output member of the archive: a filename together with the ordered list of approved
# half-open byte ranges that make up its contents. Ranges are applied in order and may
# overlap, repeat or be out of order; their concatenation is exactly what the member
# reopens to.
class ZipKit::RangeArchive::WorkOrder
  # @return [String] the filename to use inside the ZIP
  attr_reader :filename

  # @return [Array<ByteRange>] approved ranges in emission order
  attr_reader :ranges

  # @param filename [String] the filename to use inside the ZIP
  # @param ranges [Array<ByteRange, Array(Integer, Integer)>] approved ranges in
  #   emission order; two-element `[start, finish]` arrays get coerced into {ByteRange}.
  #   A single nested array of pairs is accepted too.
  def initialize(filename, *ranges)
    unless filename.is_a?(String) && !filename.empty?
      raise ArgumentError, "filename must be a non-empty String"
    end

    ranges = ranges.first if ranges.length == 1 && ranges.first.is_a?(Array) && ranges.first.first.is_a?(Array)
    @filename = filename
    @ranges = ranges.map { |range| coerce(range) }.freeze
  end

  # @return [Boolean] whether none of the approved ranges covers any bytes
  def empty?
    @ranges.all?(&:empty?)
  end

  # @return [Integer] total reopened byte count across all ranges
  def expanded_length
    @ranges.sum(&:length)
  end

  private

  def coerce(range)
    return range if range.is_a?(ZipKit::RangeArchive::ByteRange)

    ZipKit::RangeArchive::ByteRange.new(*range)
  end
end
