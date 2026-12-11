# frozen_string_literal: true

# Maps the approved global ranges of a {WorkOrder} onto the ordered layout of the source
# blocks, producing the flat, ordered list of {Segment}s that will be emitted. It also
# knows which blocks an order needs in full (verbatim eligible) and which it only slices.
#
# The global coordinate system is the reopened document: block 0 occupies
# `[0, size0)`, block 1 starts where block 0 ended, and so on in original block order.
class ZipKit::RangeArchive::Planner
  # @param blocks [Array<ZipKit::RangeArchive::SourceBlock>] blocks in original block order
  def initialize(blocks)
    @blocks = blocks.sort_by(&:block_number)
    @spans = build_spans
    @document_size = @spans.empty? ? 0 : @spans.last.fetch(:global_finish)
  end

  # @return [Integer] total expanded byte length of the reopened document
  attr_reader :document_size

  # Validates one range against the document bounds.
  #
  # @param range [ZipKit::RangeArchive::ByteRange]
  # @return [void]
  def validate!(range)
    return if range.finish <= @document_size

    raise ZipKit::RangeArchive::InvalidRange,
      "range #{range.inspect} exceeds the reopened document size of #{@document_size} bytes"
  end

  # Turns a work order into its ordered segments. Empty ranges contribute nothing.
  #
  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [Array<ZipKit::RangeArchive::Segment>]
  def segments_for(order)
    order.ranges.each { |range| validate!(range) }
    order.ranges.reject(&:empty?).flat_map { |range| segments_for_range(range) }
  end

  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [Array<Integer>] block numbers every segment of which is a whole-block take,
  #   so the block can be copied verbatim without decompressing
  def full_block_numbers_for(order)
    classify(order).reject { |_number, sliced| sliced }.keys
  end

  # @param order [ZipKit::RangeArchive::WorkOrder]
  # @return [Array<Integer>] block numbers that have at least one partial segment, which
  #   therefore have to be decompressed to produce the member
  def sliced_block_numbers_for(order)
    classify(order).select { |_number, sliced| sliced }.keys
  end

  private

  # @return [Hash{Integer => Boolean}] block number mapped to whether it needs slicing
  def classify(order)
    segments_for(order).each_with_object({}) do |segment, needs_slicing|
      block = block_by_number.fetch(segment.block_number)
      needs_slicing[segment.block_number] ||= !segment.full?(block)
    end
  end

  def build_spans
    offset = 0
    @blocks.map do |block|
      span = {
        block: block,
        block_number: block.block_number,
        global_start: offset,
        global_finish: offset + block.uncompressed_size
      }
      offset += block.uncompressed_size
      span
    end
  end

  def block_by_number
    @block_by_number ||= @blocks.to_h { |block| [block.block_number, block] }
  end

  def segments_for_range(range)
    @spans.each_with_object([]) do |span, segments|
      next if range.start >= span.fetch(:global_finish) || range.finish <= span.fetch(:global_start)

      local_start = [range.start, span.fetch(:global_start)].max - span.fetch(:global_start)
      local_finish = [range.finish, span.fetch(:global_finish)].min - span.fetch(:global_start)
      segments << ZipKit::RangeArchive::Segment.new(
        block_number: span.fetch(:block_number),
        local_start: local_start,
        local_finish: local_finish
      )
    end
  end
end
