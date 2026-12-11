# frozen_string_literal: true

# Streams a standard, readable ZIP out of approved {WorkOrder}s onto any forward-only
# destination that the existing {ZipKit::Streamer} accepts.
#
# Whole-block segments are copied as the original compressed bytes; partial segments
# inflate their block (at most once per volume) and re-deflate just the slice into a
# spliceable raw DEFLATE segment. Every member ends with a single DEFLATE terminator. The
# CRC32 and both sizes are only known once the body has been produced, so each member uses
# a ZIP data descriptor - the standard forward-only mechanism that needs no seek-back and
# stays readable on a write-once connection.
#
# Retention and the compressed-byte quota are owned by {BlockManifest}; the writer asks it
# to retain blocks before a member and release them afterwards, and records an auditable
# {EntryReport} per member.
class ZipKit::RangeArchive::Writer
  # @return [ZipKit::RangeArchive::BlockManifest] the manifest enforcing retention and quota
  attr_reader :manifest

  # @return [Array<ZipKit::RangeArchive::EntryReport>] reports of the members written so far
  attr_reader :reports

  # @param destination [#<<] the forward-only ZIP destination
  # @param blocks [Array<ZipKit::RangeArchive::SourceBlock>] all source blocks, any order
  # @param quota [Integer] maximum compressed bytes retained at once (the explicit per-work quota)
  # @param streamer [ZipKit::Streamer] optional override, normally created internally
  def initialize(destination, blocks:, quota:, streamer: nil)
    @planner = ZipKit::RangeArchive::Planner.new(blocks)
    @manifest = ZipKit::RangeArchive::BlockManifest.new(blocks, @planner, quota: quota)
    @streamer = streamer || ZipKit::Streamer.new(destination)
    @reports = []
  end

  # Convenience wrapper: builds a writer, yields it and closes the archive (central
  # directory and EOCD) afterwards.
  #
  # @param destination [#<<]
  # @param kwargs [Hash] keyword arguments for {#initialize}
  # @yieldparam writer [Writer]
  # @return [Integer] the final output offset
  def self.open(destination, **kwargs, &block)
    writer = new(destination, **kwargs)
    block.call(writer)
    writer.close
  end

  # Admits an order without writing it. The full retention schedule is validated against
  # the quota up front, so a refusal raises {QuotaExceeded}, is recorded and reads no block
  # body. Pre-admitting several orders lets the manifest hold a block across the orders that
  # share it. An already accepted order is returned unchanged.
  #
  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [ZipKit::RangeArchive::WorkOrder]
  def admit(order)
    @manifest.submit(order) unless @manifest.accepted?(order)
    order
  end

  # Writes one member, admitting it first if needed. An order that would exceed the quota
  # raises {QuotaExceeded}, is recorded as a rejection and causes no block body to be read.
  #
  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @param modification_time [Time]
  # @return [ZipKit::RangeArchive::EntryReport] the auditable report for the member
  def write_member(order, modification_time: Time.now.utc)
    admit(order)
    @manifest.begin_order!(order)

    segments = @manifest.segments_for(order)
    local_header_offset = @streamer.tell
    data_start_offset = @streamer.add_deflated_entry(
      filename: order.filename,
      modification_time: modification_time,
      use_data_descriptor: true
    )

    crc = ZipKit::StreamCRC32.new
    uncompressed_size = 0
    compressed_size = 0
    segment_locations = []

    segments.each do |segment|
      block = @manifest.block(segment.block_number)
      segment_start = @streamer.tell
      if segment.full?(block)
        emitted = @manifest.compressed_bytes_for(segment.block_number)
        @streamer << emitted
        crc.append(block.crc32, block.uncompressed_size)
        verbatim = true
      else
        baked = @manifest.baked_segment_for(segment.block_number, segment.local_start, segment.local_finish)
        emitted = baked.fetch(:bytes)
        @streamer << emitted
        crc.append(baked.fetch(:crc32), baked.fetch(:length))
        verbatim = false
      end
      compressed_size += emitted.bytesize
      uncompressed_size += segment.length
      segment_locations << {
        block_number: segment.block_number,
        verbatim: verbatim,
        start: segment_start,
        finish: @streamer.tell
      }
    end

    terminator_offset = @streamer.tell
    compressed_size += ZipKit::BlockDeflate.write_terminator(@streamer)
    end_offset = @streamer.tell

    # Emits the data descriptor and records the known CRC32 and sizes on the entry, which
    # the central directory later repeats.
    @streamer.update_last_entry_and_write_data_descriptor(
      crc32: crc.to_i,
      compressed_size: compressed_size,
      uncompressed_size: uncompressed_size
    )

    @manifest.complete_order!(order)

    report = ZipKit::RangeArchive::EntryReport.new(
      filename: order.filename,
      crc32: crc.to_i,
      compressed_size: compressed_size,
      uncompressed_size: uncompressed_size,
      local_header_offset: local_header_offset,
      data_start_offset: data_start_offset,
      terminator_offset: terminator_offset,
      end_offset: end_offset,
      segment_locations: segment_locations
    )
    @reports << report
    report
  end

  # Writes the central directory and EOCD; the destination is then a complete ZIP.
  #
  # @return [Integer] the final output offset
  def close
    @streamer.close
  end
end
