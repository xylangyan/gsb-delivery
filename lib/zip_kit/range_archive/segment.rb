# frozen_string_literal: true

# A single contiguous piece of a member: the half-open local interval
# `[local_start, local_finish)` of one source block's expanded bytes. A segment is
# `full?` when it covers the whole block, in which case the original compressed bytes can
# be copied verbatim instead of being decompressed and recompressed.
class ZipKit::RangeArchive::Segment
  # @return [Integer] original block number this segment reads from
  attr_reader :block_number

  # @return [Integer] inclusive local start offset within the block
  attr_reader :local_start

  # @return [Integer] exclusive local finish offset within the block
  attr_reader :local_finish

  # @param block_number [Integer]
  # @param local_start [Integer]
  # @param local_finish [Integer]
  def initialize(block_number:, local_start:, local_finish:)
    @block_number = block_number
    @local_start = local_start
    @local_finish = local_finish
  end

  # @return [Integer] number of expanded bytes the segment contributes
  def length
    @local_finish - @local_start
  end

  # @param block [ZipKit::RangeArchive::SourceBlock]
  # @return [Boolean] whether the segment spans the entire block (verbatim eligible)
  def full?(block)
    @local_start.zero? && @local_finish == block.uncompressed_size
  end

  # @return [Array(Integer, Integer, Integer)] the `[block_number, local_start, local_finish]` triple
  def to_a
    [@block_number, @local_start, @local_finish]
  end

  def inspect
    "#<#{self.class} block=#{@block_number} [#{@local_start},#{@local_finish})>"
  end
end
