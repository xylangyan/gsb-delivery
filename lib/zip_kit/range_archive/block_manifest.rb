# frozen_string_literal: true

require "zlib"

# Owns the source blocks for one output volume and enforces the retention contract:
#
# * a block stays retained while any accepted, not-yet-written order still has an approved
#   range on it - a slice already emitted never releases the source block early;
# * the compressed bytes held at any moment must fit inside the explicit byte quota, which
#   is checked at submission time, before any block body gets read;
# * every block body is read at most once, and every sliced block is inflated at most once
#   per volume. On that single inflation all of the block's needed slices are "baked" into
#   spliceable compressed segments at once and the expanded bytes are dropped immediately,
#   so the only large working buffer at any time is one decompressed block.
#
# Admission simulates the write schedule (orders written in submission order, blocks fed in
# block-number order) using trusted metadata only, so a rejected order never pulls a body.
class ZipKit::RangeArchive::BlockManifest
  # One currently retained block: its single-read compressed bytes and, for partial use,
  # spliceable compressed segments baked from a single inflation. The expanded plaintext is
  # only ever a local variable during {#bake!} and is never retained.
  class RetainedBlock
    attr_reader :block, :compressed_bytes, :retained_at_order

    def initialize(block, compressed_bytes, retained_at_order)
      @block = block
      @compressed_bytes = compressed_bytes
      @retained_at_order = retained_at_order
      @baked_segments = {}
      @baked = false
    end

    # @return [Boolean] whether the partial segments have already been produced
    def baked?
      @baked
    end

    # Inflates the block once and re-deflates every needed local interval into a cached
    # spliceable segment and CRC. The inflated plaintext goes out of scope on return.
    #
    # @param intervals [Array<Array(Integer, Integer)>] distinct `[start, finish)` slices
    # @return [void]
    def bake!(intervals)
      return if @baked

      inflater = Zlib::Inflate.new(-Zlib::MAX_WBITS)
      plaintext = inflater.inflate(@compressed_bytes)
      inflater.close
      intervals.each do |local_start, local_finish|
        slice = plaintext.byteslice(local_start, local_finish - local_start)
        @baked_segments[[local_start, local_finish]] = {
          bytes: ZipKit::BlockDeflate.deflate_spliceable_chunk(slice),
          crc32: Zlib.crc32(slice),
          length: slice.bytesize
        }
      end
      @baked = true
    end

    # @param local_start [Integer]
    # @param local_finish [Integer]
    # @return [Hash] the previously baked segment: `:bytes`, `:crc32` and `:length`
    def baked_segment(local_start, local_finish)
      @baked_segments.fetch([local_start, local_finish])
    end
  end

  # The recorded outcome of an admission attempt.
  class Rejection
    attr_reader :order, :reason

    def initialize(order, reason)
      @order = order
      @reason = reason
    end
  end

  # An observed retention or release of a block's compressed bytes.
  class RetentionEvent
    attr_reader :block_number, :compressed_size, :kind, :order_index

    def initialize(block_number:, compressed_size:, kind:, order_index:)
      @block_number = block_number
      @compressed_size = compressed_size
      @kind = kind
      @order_index = order_index
    end

    def retained?
      @kind == :retained
    end

    def released?
      @kind == :released
    end
  end

  private_constant :RetainedBlock, :Rejection, :RetentionEvent

  # @param blocks [Array<ZipKit::RangeArchive::SourceBlock>] all blocks of the source, in any order
  # @param planner [ZipKit::RangeArchive::Planner]
  # @param quota [Integer] maximum compressed bytes that may be retained simultaneously
  def initialize(blocks, planner, quota:)
    raise ArgumentError, "quota must be non-negative" unless quota.is_a?(Integer) && quota >= 0

    @blocks_by_number = blocks.sort_by(&:block_number).to_h { |block| [block.block_number, block] }
    @planner = planner
    @quota = quota

    @accepted = [] # [order, segments, needed_block_numbers] in submission order
    @retained = {} # block number => RetainedBlock
    @partial_intervals = Hash.new { |hash, key| hash[key] = [] } # block number => distinct partial slices
    @rejection_log = []
    @retention_events = []
    @body_read_counts = Hash.new(0)
    @inflation_counts = Hash.new(0)
  end

  # @return [Integer] the explicit compressed-byte quota
  attr_reader :quota

  # @return [Array<ZipKit::RangeArchive::WorkOrder>] accepted orders in submission order
  def accepted_orders
    @accepted.map(&:first)
  end

  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [Boolean] whether the order has already been admitted
  def accepted?(order)
    @accepted.any? { |stored| stored.first.equal?(order) }
  end

  # @return [Array<Rejection>] admission attempts that were refused, with their reasons
  def rejections
    @rejection_log.dup
  end

  # @return [Array<RetentionEvent>] every actual retention and release, in occurrence order
  def retention_events
    @retention_events.dup
  end

  # @return [Array<Integer>] block numbers currently holding compressed bytes
  def retained_block_numbers
    @retained.keys.sort
  end

  # @return [Integer] compressed bytes currently held
  def retained_compressed_bytes
    @retained.each_value.sum { |entry| entry.compressed_bytes.bytesize }
  end

  # @param block_number [Integer]
  # @return [Integer] how many times the block body was pulled (0 or 1 for a valid volume)
  def body_read_count(block_number)
    @body_read_counts.fetch(block_number, 0)
  end

  # @param block_number [Integer]
  # @return [Integer] how many times the block was actually inflated (survives eviction)
  def inflation_count(block_number)
    @inflation_counts.fetch(block_number, 0)
  end

  # Admits an order after validating its ranges and proving the retention schedule fits the
  # quota. Raises on rejection and records it; a rejected order reads no block body and is
  # not part of the accepted schedule.
  #
  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [ZipKit::RangeArchive::WorkOrder] the accepted order
  def submit(order)
    segments = @planner.segments_for(order)
    needed = segments.map(&:block_number).uniq.sort
    reject_unrereadable_blocks!(needed)
    peak = simulated_peak_retention(@accepted.map(&:last) + [needed])

    if peak > @quota
      error = ZipKit::RangeArchive::QuotaExceeded.new(
        "order #{order.filename.inspect} would retain #{peak} compressed bytes but the quota is #{@quota}"
      )
      @rejection_log << Rejection.new(order, error.message)
      raise error
    end

    register_partial_intervals!(segments)
    @accepted << [order, segments, needed]
    order
  end

  # Retains every block an order needs, reading each single-read body the first time only.
  # A block already retained for an earlier accepted order is reused, never read again. A
  # partially used block is baked on the spot - one inflation producing all its slices.
  # Called by the writer immediately before emitting the order.
  #
  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [void]
  def begin_order!(order)
    _stored_order, _segments, needed = lookup(order)
    order_index = index_of(order)
    needed.each do |block_number|
      next if @retained.key?(block_number)

      block = @blocks_by_number.fetch(block_number)
      if retained_compressed_bytes + block.compressed_size > @quota
        raise ZipKit::RangeArchive::QuotaExceeded,
          "retaining block #{block_number} (#{block.compressed_size} bytes) would exceed the quota of #{@quota}"
      end
      compressed_bytes = block.read_compressed_body!
      @body_read_counts[block_number] += 1
      retained = RetainedBlock.new(block, compressed_bytes, order_index)
      unless @partial_intervals[block_number].empty?
        retained.bake!(@partial_intervals[block_number])
        @inflation_counts[block_number] += 1
      end
      @retained[block_number] = retained
      @retention_events << RetentionEvent.new(block_number: block_number,
        compressed_size: block.compressed_size, kind: :retained, order_index: order_index)
    end
  end

  # Releases blocks whose last needing accepted order is the one just written. A block any
  # later accepted order still has an approved range on stays retained, so an emitted slice
  # never releases its source block early.
  #
  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [void]
  def complete_order!(order)
    _stored_order, _segments, needed = lookup(order)
    order_index = index_of(order)
    needed.uniq.each do |block_number|
      next unless last_order_index_needing(block_number) == order_index

      block = @retained.delete(block_number).block
      @retention_events << RetentionEvent.new(block_number: block_number,
        compressed_size: block.compressed_size, kind: :released, order_index: order_index)
    end
  end

  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [Array<ZipKit::RangeArchive::Segment>] the planned segments of an accepted order
  def segments_for(order)
    lookup(order).fetch(1)
  end

  # @param block_number [Integer]
  # @return [String] the retained raw DEFLATE bytes for a verbatim whole-block segment
  def compressed_bytes_for(block_number)
    @retained.fetch(block_number).compressed_bytes
  end

  # @param block_number [Integer]
  # @param local_start [Integer]
  # @param local_finish [Integer]
  # @return [Hash] the baked segment (`:bytes`, `:crc32`, `:length`) for a partial slice
  def baked_segment_for(block_number, local_start, local_finish)
    @retained.fetch(block_number).baked_segment(local_start, local_finish)
  end

  # @param block_number [Integer]
  # @return [ZipKit::RangeArchive::SourceBlock]
  def block(block_number)
    @blocks_by_number.fetch(block_number)
  end

  private

  def index_of(order)
    @accepted.index { |stored| stored.first.equal?(order) }
  end

  def lookup(order)
    @accepted.find { |stored| stored.first.equal?(order) } or
      raise ArgumentError, "unknown order #{order.filename.inspect}"
  end

  # Single-read bodies cannot be pulled twice, so an order needing a block already read and
  # released is refused up front rather than failing deep inside retention.
  def reject_unrereadable_blocks!(needed)
    needed.each do |block_number|
      block = @blocks_by_number.fetch(block_number)
      next unless block.consumed? && !@retained.key?(block_number)

      raise ArgumentError,
        "block #{block_number} was already read and released; admit every order that " \
        "needs it before its last writer completes"
    end
  end

  # Collects the distinct partial slices per block across all accepted orders. A block is
  # baked the first time it gets retained, so new partial intervals cannot be admitted for a
  # block that is already held - such orders must be admitted before writing starts.
  def register_partial_intervals!(segments)
    segments.each do |segment|
      block = @blocks_by_number.fetch(segment.block_number)
      next if segment.full?(block)

      if @retained.key?(segment.block_number)
        raise ArgumentError,
          "block #{segment.block_number} is already retained and baked; admit every order " \
          "that slices a block before writing the first member that retains it"
      end
      interval = [segment.local_start, segment.local_finish]
      intervals = @partial_intervals[segment.block_number]
      intervals << interval unless intervals.include?(interval)
    end
  end

  # @return [Integer] the highest submission index of an accepted order still needing the block
  def last_order_index_needing(block_number)
    last_index = nil
    @accepted.each_with_index do |(_order, _segments, needed), index|
      last_index = index if needed.include?(block_number)
    end
    last_index or raise ArgumentError, "block #{block_number} is not needed by any accepted order"
  end

  # Walks the schedule keeping a block retained from its first needing order until the last
  # order that needs it completes, and returns the peak simultaneous compressed byte usage.
  def simulated_peak_retention(schedule)
    retained = {}
    peak = 0
    schedule.each_with_index do |needed, order_index|
      needed.each do |block_number|
        next if retained.key?(block_number)

        retained[block_number] = @blocks_by_number.fetch(block_number).compressed_size
      end
      peak = retained.values.sum if retained.values.sum > peak
      needed.uniq.each do |block_number|
        still_needed = schedule[(order_index + 1)..].any? { |later| later.include?(block_number) }
        retained.delete(block_number) unless still_needed
      end
    end
    peak
  end
end
