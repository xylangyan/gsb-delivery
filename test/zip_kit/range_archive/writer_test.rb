require "test_helper"
require "stringio"

class ZipKit::RangeArchive::WriterTest < TestCase
  # A destination that only allows forward appends; anything a write-once connection
  # cannot do raises.
  class ForwardOnlySink
    def initialize
      @buf = "".b
    end

    def <<(bytes)
      @buf << bytes.b
      self
    end

    def seek(*) = raise "seek is not allowed on a forward-only connection"
    def read(*) = raise "read is not allowed on a forward-only connection"
    def pos = raise "pos is not allowed on a forward-only connection"

    def to_s = @buf
    def bytesize = @buf.bytesize
  end

  # A compressed-body source that can be pulled exactly once.
  class OneShotBody
    attr_reader :read_count

    def initialize(bytes)
      @bytes = bytes
      @read_count = 0
    end

    def read(n)
      raise "the single-read body was consumed twice" unless @read_count.zero?
      raise "expected a read of #{@bytes.bytesize} bytes, got #{n}" unless n == @bytes.bytesize
      @read_count += 1
      @bytes
    end
  end

  PLAINTEXTS = {0 => "ABCD", 1 => "EFGH", 2 => "IJKL"}.freeze

  def setup
    super
    @bodies = {}
    @blocks = PLAINTEXTS.map do |number, plain|
      compressed = ZipKit::BlockDeflate.deflate_chunk(plain)
      body = OneShotBody.new(compressed)
      @bodies[number] = body
      ZipKit::RangeArchive::SourceBlock.new(
        block_number: number,
        compressed_size: compressed.bytesize,
        uncompressed_size: plain.bytesize,
        crc32: Zlib.crc32(plain),
        body: body
      )
    end
    @document = PLAINTEXTS.sort.map(&:last).join
  end

  def build_writer(sink = ForwardOnlySink.new, quota: @blocks.sum(&:compressed_size))
    @sink = sink
    ZipKit::RangeArchive::Writer.new(sink, blocks: @blocks, quota: quota)
  end

  def reopen(zip_bytes)
    entries = ZipKit::FileReader.read_zip_structure(io: StringIO.new(zip_bytes))
    entries.each_with_object({}) do |entry, contents|
      extractor = entry.extractor_from(StringIO.new(zip_bytes))
      data = +"".b
      data << extractor.extract(1024) until extractor.eof?
      contents[entry.filename] = {
        data: data,
        crc32: entry.crc32,
        compressed_size: entry.compressed_size,
        uncompressed_size: entry.uncompressed_size,
        storage_mode: entry.storage_mode,
        local_file_header_offset: entry.local_file_header_offset
      }
    end
  end

  describe "the worked three-block example" do
    test "reopens the two members to the exact expected bytes on a forward-only sink" do
      writer = build_writer
      member1 = ZipKit::RangeArchive::WorkOrder.new("member1.bin", [1, 7], [4, 8], [2, 4])
      member2 = ZipKit::RangeArchive::WorkOrder.new("member2.bin", [0, 1], [8, 8])
      writer.admit(member1)
      writer.admit(member2)
      report1 = writer.write_member(member1)
      report2 = writer.write_member(member2)
      writer.close

      contents = reopen(@sink.to_s)
      assert_equal "BCDEFGEFGHCD", contents.fetch("member1.bin").fetch(:data)
      assert_equal "A", contents.fetch("member2.bin").fetch(:data)

      assert_equal "BCDEFGEFGHCD".bytesize, report1.uncompressed_size
      assert_equal Zlib.crc32("BCDEFGEFGHCD"), report1.crc32
      assert_equal 1, report2.uncompressed_size
      assert_equal Zlib.crc32("A"), report2.crc32
      assert report2.terminator_offset < report2.end_offset
    end

    test "opens with rubyzip as a standard archive" do
      writer = build_writer
      member1 = ZipKit::RangeArchive::WorkOrder.new("member1.bin", [1, 7], [4, 8], [2, 4])
      member2 = ZipKit::RangeArchive::WorkOrder.new("member2.bin", [0, 1], [8, 8])
      writer.admit(member1)
      writer.admit(member2)
      writer.write_member(member1)
      writer.write_member(member2)
      writer.close

      Dir.mktmpdir do |dir|
        path = File.join(dir, "out.zip")
        File.binwrite(path, @sink.to_s)
        Zip::File.open(path) do |zip|
          assert_equal "BCDEFGEFGHCD", zip.find_entry("member1.bin").get_input_stream.read
          assert_equal "A", zip.find_entry("member2.bin").get_input_stream.read
        end
      end
    end

    test "keeps a whole block's original compressed bytes verbatim at the output location" do
      writer = build_writer
      member1 = ZipKit::RangeArchive::WorkOrder.new("member1.bin", [1, 7], [4, 8], [2, 4])
      writer.admit(member1)
      report = writer.write_member(member1)
      writer.close

      full_efgh = report.segment_locations.find { |location| location[:block_number] == 1 && location[:verbatim] }
      refute_nil full_efgh
      emitted = @sink.to_s.byteslice(full_efgh[:start], full_efgh[:finish] - full_efgh[:start])
      assert_equal ZipKit::BlockDeflate.deflate_chunk("EFGH"), emitted
    end

    test "reads each needed body once, inflates shared slices once, and never touches the unused block" do
      writer = build_writer
      member1 = ZipKit::RangeArchive::WorkOrder.new("member1.bin", [1, 7], [4, 8], [2, 4])
      member2 = ZipKit::RangeArchive::WorkOrder.new("member2.bin", [0, 1], [8, 8])
      writer.admit(member1)
      writer.admit(member2)
      writer.write_member(member1)
      writer.write_member(member2)
      writer.close

      assert_equal 1, @bodies[0].read_count
      assert_equal 1, @bodies[1].read_count
      assert_equal 0, @bodies[2].read_count
      refute @blocks.fetch(2).consumed?

      # Block 0 is sliced by both members but must be inflated a single time per volume.
      assert_equal 1, writer.manifest.inflation_count(0)
      assert_equal 1, writer.manifest.inflation_count(1)
      assert_equal 0, writer.manifest.inflation_count(2)
    end

    test "holds no block past the quota at any retention point" do
      quota = @blocks.sum(&:compressed_size)
      writer = build_writer(quota: quota)
      member1 = ZipKit::RangeArchive::WorkOrder.new("member1.bin", [1, 7], [4, 8], [2, 4])
      member2 = ZipKit::RangeArchive::WorkOrder.new("member2.bin", [0, 1], [8, 8])
      writer.admit(member1)
      writer.admit(member2)
      writer.write_member(member1)
      writer.write_member(member2)
      writer.close

      sizes = @blocks.to_h { |block| [block.block_number, block.compressed_size] }
      held = {}
      writer.manifest.retention_events.each do |event|
        if event.retained?
          held[event.block_number] = sizes.fetch(event.block_number)
        else
          held.delete(event.block_number)
        end
        assert_operator held.values.sum, :<=, quota
      end
      assert_empty held
    end
  end

  describe "range semantics" do
    test "supports overlapping, repeated and out-of-order ranges" do
      writer = build_writer
      order = ZipKit::RangeArchive::WorkOrder.new("scrambled.bin", [2, 5], [0, 2], [2, 5], [10, 12])
      writer.admit(order)
      writer.write_member(order)
      writer.close

      expected = [[2, 5], [0, 2], [2, 5], [10, 12]].map { |a, b| @document.byteslice(a, b - a) }.join
      assert_equal expected, reopen(@sink.to_s).fetch("scrambled.bin").fetch(:data)
    end

    test "rejects a range past the document end without reading a body" do
      writer = build_writer
      order = ZipKit::RangeArchive::WorkOrder.new("bad.bin", [0, 99])
      assert_raises(ZipKit::RangeArchive::InvalidRange) { writer.admit(order) }
      assert_equal 0, @bodies.values.sum(&:read_count)
      assert_empty writer.manifest.accepted_orders
    end

    test "rejects malformed ranges" do
      assert_raises(ZipKit::RangeArchive::InvalidRange) { ZipKit::RangeArchive::ByteRange.new(-1, 2) }
      assert_raises(ZipKit::RangeArchive::InvalidRange) { ZipKit::RangeArchive::ByteRange.new(3, 2) }
    end
  end

  describe "verbatim and inflation behavior" do
    test "a whole-block order never inflates and emits the original compressed bytes" do
      writer = build_writer
      order = ZipKit::RangeArchive::WorkOrder.new("full.bin", [4, 8])
      writer.admit(order)
      report = writer.write_member(order)
      writer.close

      assert_equal 0, writer.manifest.inflation_count(1)
      location = report.segment_locations.fetch(0)
      assert location.fetch(:verbatim)
      emitted = @sink.to_s.byteslice(location[:start], location[:finish] - location[:start])
      assert_equal ZipKit::BlockDeflate.deflate_chunk("EFGH"), emitted
    end

    test "a zero quota admits an empty order but rejects any order needing a block" do
      writer = build_writer(quota: 0)
      empty = ZipKit::RangeArchive::WorkOrder.new("empty.bin", [8, 8])
      writer.admit(empty)
      report = writer.write_member(empty)
      writer.close
      assert_equal 0, report.uncompressed_size

      needing = ZipKit::RangeArchive::WorkOrder.new("needs.bin", [0, 1])
      other = build_writer(quota: 0)
      assert_raises(ZipKit::RangeArchive::QuotaExceeded) { other.admit(needing) }
      assert_equal 0, @bodies.values.sum(&:read_count)
    end
  end

  describe "SourceBlock single-read contract" do
    test "raises on a second read and on a short read" do
      compressed = ZipKit::BlockDeflate.deflate_chunk("ABCD")
      block = ZipKit::RangeArchive::SourceBlock.new(
        block_number: 0, compressed_size: compressed.bytesize,
        uncompressed_size: 4, crc32: Zlib.crc32("ABCD"), body: StringIO.new(compressed)
      )
      assert_equal compressed, block.read_compressed_body!
      assert block.consumed?
      assert_raises(ZipKit::RangeArchive::BodyAlreadyRead) { block.read_compressed_body! }

      short = ZipKit::RangeArchive::SourceBlock.new(
        block_number: 1, compressed_size: compressed.bytesize,
        uncompressed_size: 4, crc32: 0, body: StringIO.new("z")
      )
      assert_raises(ZipKit::RangeArchive::BodyReadFailed) { short.read_compressed_body! }
    end

    test "rejects a new partial slice admitted after its block was already retained and baked" do
      writer = build_writer
      first = ZipKit::RangeArchive::WorkOrder.new("first.bin", [0, 2])
      keeping = ZipKit::RangeArchive::WorkOrder.new("keeping.bin", [1, 2])
      late = ZipKit::RangeArchive::WorkOrder.new("late.bin", [1, 3])
      writer.admit(first)
      writer.admit(keeping)
      writer.write_member(first) # block 0 stays retained because `keeping` still needs it
      assert_includes writer.manifest.retained_block_numbers, 0
      assert_raises(ArgumentError) { writer.admit(late) }
    end

    test "rejects an order needing a single-read block that was already read and released" do
      writer = build_writer
      only = ZipKit::RangeArchive::WorkOrder.new("only.bin", [0, 2])
      writer.admit(only)
      writer.write_member(only) # block 0 is released once its last writer completes
      refute_includes writer.manifest.retained_block_numbers, 0

      reusing = ZipKit::RangeArchive::WorkOrder.new("reuse.bin", [1, 2])
      assert_raises(ArgumentError) { writer.admit(reusing) }
      assert_equal 1, @bodies[0].read_count
    end
  end

  describe "empty members" do
    test "writes an auditable, readable empty member with a real terminator" do
      writer = build_writer
      order = ZipKit::RangeArchive::WorkOrder.new("empty.bin", [8, 8])
      writer.admit(order)
      report = writer.write_member(order)
      writer.close

      contents = reopen(@sink.to_s).fetch("empty.bin")
      assert_equal "", contents.fetch(:data)
      assert_equal 0, contents.fetch(:uncompressed_size)
      assert_equal 0, contents.fetch(:crc32)
      assert report.empty?
      assert_equal 2, report.compressed_size # only the DEFLATE terminator
      assert_equal 0, report.uncompressed_size
      assert_equal 0, @bodies.values.sum(&:read_count)
    end
  end

  describe "quota and retention" do
    def two_block_writer(quota)
      bodies = {}
      blocks = ["A", "B"].each_with_index.map do |letter, index|
        compressed = ZipKit::BlockDeflate.deflate_chunk(letter * 64)
        body = OneShotBody.new(compressed)
        bodies[index] = body
        ZipKit::RangeArchive::SourceBlock.new(
          block_number: index,
          compressed_size: compressed.bytesize,
          uncompressed_size: (letter * 64).bytesize,
          crc32: Zlib.crc32(letter * 64),
          body: body
        )
      end
      [ZipKit::RangeArchive::Writer.new(ForwardOnlySink.new, blocks: blocks, quota: quota), blocks, bodies]
    end

    test "accepts A1,A2,B1,B2 within the larger single-block quota and reads each block once" do
      size_a = ZipKit::BlockDeflate.deflate_chunk("A" * 64).bytesize
      size_b = ZipKit::BlockDeflate.deflate_chunk("B" * 64).bytesize
      writer, _blocks, bodies = two_block_writer([size_a, size_b].max)

      orders = %w[A1 A2 B1 B2].map do |name|
        block_number = name.start_with?("A") ? 0 : 1
        ZipKit::RangeArchive::WorkOrder.new("#{name}.bin", [block_number * 64, (block_number + 1) * 64])
      end
      orders.each { |order| writer.admit(order) }
      orders.each { |order| writer.write_member(order) }
      writer.close

      assert_equal 1, bodies[0].read_count
      assert_equal 1, bodies[1].read_count
      kinds = writer.manifest.retention_events.map(&:kind)
      assert_equal [:retained, :released, :retained, :released], kinds
    end

    test "rejects the interleaved A1,B1,A2,B2 schedule under the smaller quota without pulling a body" do
      size_a = ZipKit::BlockDeflate.deflate_chunk("A" * 64).bytesize
      size_b = ZipKit::BlockDeflate.deflate_chunk("B" * 64).bytesize
      smaller_quota = [size_a, size_b].max
      writer, _blocks, bodies = two_block_writer(smaller_quota)

      order_for = ->(name) {
        block_number = name.start_with?("A") ? 0 : 1
        ZipKit::RangeArchive::WorkOrder.new("#{name}.bin", [block_number * 64, (block_number + 1) * 64])
      }
      writer.admit(order_for.call("A1"))
      writer.admit(order_for.call("B1"))

      assert_raises(ZipKit::RangeArchive::QuotaExceeded) { writer.admit(order_for.call("A2")) }
      assert_equal 1, writer.manifest.rejections.length
      assert_equal 0, bodies.values.sum(&:read_count)
    end

    test "admits the interleaved schedule once the quota covers both blocks" do
      size_a = ZipKit::BlockDeflate.deflate_chunk("A" * 64).bytesize
      size_b = ZipKit::BlockDeflate.deflate_chunk("B" * 64).bytesize
      writer, _blocks, _bodies = two_block_writer(size_a + size_b)

      order_for = ->(name) {
        block_number = name.start_with?("A") ? 0 : 1
        ZipKit::RangeArchive::WorkOrder.new("#{name}.bin", [block_number * 64, (block_number + 1) * 64])
      }
      %w[A1 B1 A2 B2].each { |name| writer.admit(order_for.call(name)) }
      assert_equal 4, writer.manifest.accepted_orders.length
      assert_empty writer.manifest.rejections
    end
  end

  describe "reports and observability" do
    test "exposes per-member sizes, CRC and real termination positions" do
      writer = build_writer
      order = ZipKit::RangeArchive::WorkOrder.new("member.bin", [1, 7])
      writer.admit(order)
      report = writer.write_member(order)
      writer.close

      contents = reopen(@sink.to_s).fetch("member.bin")
      assert_equal contents.fetch(:crc32), report.crc32
      assert_equal contents.fetch(:compressed_size), report.compressed_size
      assert_equal contents.fetch(:uncompressed_size), report.uncompressed_size
      assert_equal contents.fetch(:local_file_header_offset), report.local_header_offset
      header_size = local_header_size(@sink.to_s, report.local_header_offset)
      assert_equal report.data_start_offset, report.local_header_offset + header_size
      assert_equal report.end_offset, report.terminator_offset + 2
      assert_operator report.local_header_offset, :<, report.data_start_offset
      assert_operator report.terminator_offset, :<=, report.end_offset
    end

    test "records every actual retention and release in order" do
      writer = build_writer
      member1 = ZipKit::RangeArchive::WorkOrder.new("member1.bin", [1, 7], [4, 8], [2, 4])
      member2 = ZipKit::RangeArchive::WorkOrder.new("member2.bin", [0, 1], [8, 8])
      writer.admit(member1)
      writer.admit(member2)
      writer.write_member(member1)
      writer.write_member(member2)
      writer.close

      events = writer.manifest.retention_events
      assert_equal [0, 1], events.select(&:retained?).map(&:block_number)
      assert_equal [1, 0], events.select(&:released?).map(&:block_number)
      assert writer.manifest.retained_block_numbers.empty?
    end
  end

  private

  def local_header_size(zip_bytes, header_offset)
    # signature(4) + fixed fields(26) = 30, then filename and extra lengths
    fixed = zip_bytes.byteslice(header_offset + 26, 4).unpack("vv")
    30 + fixed.sum
  end
end
