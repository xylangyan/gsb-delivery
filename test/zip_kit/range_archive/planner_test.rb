require "test_helper"

class ZipKit::RangeArchive::PlannerTest < TestCase
  def block(number, size)
    ZipKit::RangeArchive::SourceBlock.new(
      block_number: number,
      compressed_size: size + 1,
      uncompressed_size: size,
      crc32: Zlib.crc32("x" * size),
      body: StringIO.new("c" * (size + 1))
    )
  end

  def planner
    # blocks 0..2 covering 4 bytes each: document of 12 bytes
    ZipKit::RangeArchive::Planner.new([block(2, 4), block(0, 4), block(1, 4)])
  end

  describe "#segments_for" do
    test "maps global ranges onto blocks in original block order regardless of input order" do
      order = ZipKit::RangeArchive::WorkOrder.new("m.bin", [1, 7], [4, 8], [2, 4])
      triples = planner.segments_for(order).map(&:to_a)
      assert_equal [[0, 1, 4], [1, 0, 3], [1, 0, 4], [0, 2, 4]], triples
    end

    test "drops empty ranges" do
      order = ZipKit::RangeArchive::WorkOrder.new("m.bin", [8, 8], [0, 0])
      assert_empty planner.segments_for(order)
    end

    test "keeps overlapping and repeated ranges as repeated segments" do
      order = ZipKit::RangeArchive::WorkOrder.new("m.bin", [0, 2], [0, 2])
      assert_equal [[0, 0, 2], [0, 0, 2]], planner.segments_for(order).map(&:to_a)
    end

    test "rejects a range beyond the document" do
      order = ZipKit::RangeArchive::WorkOrder.new("m.bin", [0, 13])
      assert_raises(ZipKit::RangeArchive::InvalidRange) { planner.segments_for(order) }
    end
  end

  describe "full versus sliced classification" do
    test "treats a whole-block take as verbatim eligible" do
      order = ZipKit::RangeArchive::WorkOrder.new("m.bin", [4, 8])
      assert_equal [1], planner.full_block_numbers_for(order)
      assert_empty planner.sliced_block_numbers_for(order)
    end

    test "marks a block as sliced when any segment is partial, even if coverage completes the block" do
      order = ZipKit::RangeArchive::WorkOrder.new("m.bin", [4, 6], [6, 8])
      assert_includes planner.sliced_block_numbers_for(order), 1
      refute_includes planner.full_block_numbers_for(order), 1
    end
  end

  describe "value objects" do
    test "ByteRange accepts equality, length and emptiness" do
      range = ZipKit::RangeArchive::ByteRange.new(2, 5)
      assert_equal 3, range.length
      refute range.empty?
      assert_equal [2, 5], range.to_a
      assert_equal range, ZipKit::RangeArchive::ByteRange.new(2, 5)
      assert ZipKit::RangeArchive::ByteRange.new(7, 7).empty?
    end

    test "WorkOrder accepts ByteRange objects, pairs and nested pairs" do
      direct = ZipKit::RangeArchive::ByteRange.new(0, 1)
      from_objects = ZipKit::RangeArchive::WorkOrder.new("a", direct)
      from_pairs = ZipKit::RangeArchive::WorkOrder.new("b", [0, 1], [8, 8])
      from_nested = ZipKit::RangeArchive::WorkOrder.new("c", [[0, 1], [8, 8]])
      assert_equal [0, 1], from_objects.ranges.first.to_a
      assert_equal [[0, 1], [8, 8]], from_pairs.ranges.map(&:to_a)
      assert_equal [[0, 1], [8, 8]], from_nested.ranges.map(&:to_a)
      assert from_pairs.expanded_length == 1
    end
  end
end
