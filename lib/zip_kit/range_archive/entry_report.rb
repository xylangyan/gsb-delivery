# frozen_string_literal: true

# The auditable record of one member as it was written into the ZIP. It exposes the exact
# compressed and expanded lengths and CRC32 that went into both the local and central
# directory headers, together with the real byte positions in the finished product.
class ZipKit::RangeArchive::EntryReport
  # @return [String] the member filename
  attr_reader :filename

  # @return [Integer] CRC32 of the reopened bytes
  attr_reader :crc32

  # @return [Integer] compressed byte length occupied in the ZIP
  attr_reader :compressed_size

  # @return [Integer] expanded byte length of the member
  attr_reader :uncompressed_size

  # @return [Integer] offset of the local file header in the ZIP
  attr_reader :local_header_offset

  # @return [Integer] offset at which the member's compressed data starts
  attr_reader :data_start_offset

  # @return [Integer] offset at which the DEFLATE end marker was written
  attr_reader :terminator_offset

  # @return [Integer] offset immediately after the member's compressed data
  attr_reader :end_offset

  # @return [Array<Hash>] per-segment output locations, each with the block number,
  #   whether the original compressed bytes were copied verbatim, and the byte range
  #   `[start, finish)` those bytes occupy in the finished ZIP
  attr_reader :segment_locations

  def initialize(filename:, crc32:, compressed_size:, uncompressed_size:, local_header_offset:,
    data_start_offset:, terminator_offset:, end_offset:, segment_locations:)
    @filename = filename
    @crc32 = crc32
    @compressed_size = compressed_size
    @uncompressed_size = uncompressed_size
    @local_header_offset = local_header_offset
    @data_start_offset = data_start_offset
    @terminator_offset = terminator_offset
    @end_offset = end_offset
    @segment_locations = segment_locations
  end

  # @return [Boolean] whether the member reopened to zero bytes
  def empty?
    @uncompressed_size.zero?
  end

  def to_h
    {
      filename: @filename,
      crc32: @crc32,
      compressed_size: @compressed_size,
      uncompressed_size: @uncompressed_size,
      local_header_offset: @local_header_offset,
      data_start_offset: @data_start_offset,
      terminator_offset: @terminator_offset,
      end_offset: @end_offset
    }
  end
end
