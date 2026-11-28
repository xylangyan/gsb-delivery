# frozen-string-literal: true

require "minitest/autorun"
require "down/stream_window"
require "down/chunked_io"

# Controlled upstream double: chunking and closing are fully observable, so a
# single network stream can be proven to open once and close once.
class ControlledStream
  attr_reader :open_count, :close_count, :yielded_chunks

  def initialize(chunks)
    @chunks         = chunks.map { |chunk| chunk.b }
    @open_count     = 0
    @close_count    = 0
    @yielded_chunks = []
  end

  def enumerator
    chunks = @chunks
    stream = self

    Enumerator.new do |yielder|
      stream.send(:opened!)
      begin
        chunks.each do |chunk|
          @yielded_chunks << chunk
          yielder << chunk
        end
      ensure
        stream.send(:closed!)
      end
    end
  end

  private

  def opened!
    @open_count += 1
  end

  def closed!
    @close_count += 1
  end
end

describe "Down::StreamWindow" do
  # "aβ\r\n正文" split into one-byte chunks: the two UTF-8 bytes of β, the
  # carriage return and the line feed each live in their own chunk.
  SAMPLE_CHUNKS = ["a", "\xCE", "\xB2", "\r", "\n",
                   "\xE6", "\xAD", "\xA3", "\xE6", "\x96", "\x87"].freeze
  SAMPLE_BYTES  = SAMPLE_CHUNKS.join.b.freeze

  def window(chunks: SAMPLE_CHUNKS, max_buffer_size: nil, **options)
    @stream = ControlledStream.new(chunks)
    Down::StreamWindow.new(chunks: @stream.enumerator, max_buffer_size: max_buffer_size, **options)
  end

  describe "two reading windows" do
    it "streams the controlled chunks unchanged through one upstream" do
      io = window
      io.text_window.read
      io.byte_window.read

      assert_equal SAMPLE_CHUNKS.map(&:b), @stream.yielded_chunks
      assert_equal 1, @stream.open_count
    end

    it "delivers a text line only once the complete line ending was retrieved" do
      io = window

      assert_equal "aβ\r\n", io.text_window.gets
      assert_equal 5, io.text_window.pos
    end

    it "chomps the line ending while still advancing over its original bytes" do
      io = window

      assert_equal "aβ", io.text_window.gets(chomp: true)
      assert_equal 5, io.text_window.pos
    end

    it "keeps reading after a carriage return and a line feed arriving separately" do
      io = window

      io.text_window.gets
      assert_equal "正文", io.text_window.gets
      assert_equal SAMPLE_BYTES.bytesize, io.text_window.pos
      assert_nil io.text_window.gets
    end

    it "does not retrieve past a line ending that lands on a chunk boundary" do
      chunks = Enumerator.new do |yielder|
        yielder << "a\n"
        yielder << "b\n"
        raise "never reached"
      end
      io = Down::StreamWindow.new(chunks: chunks)

      assert_equal "a\n", io.text_window.gets
      io.close
    end

    it "lets the byte window stop in the middle of a multibyte character" do
      io = window

      assert_equal "a".b, io.byte_window.read(1)
      marker = io.byte_window.retain
      assert_equal 1, marker.position

      assert_equal "\xCE".b, io.byte_window.read(1) # first byte of β only
      assert_equal 2, io.byte_window.pos

      io.byte_window.seek(marker)
      assert_equal 1, io.byte_window.pos
      assert_equal "β".b, io.byte_window.read(2)
      marker.release
    end

    it "hands each window its own retained-position token" do
      io = window

      text_marker = io.text_window.retain
      byte_marker = io.byte_window.retain

      refute_equal text_marker.id, byte_marker.id
      assert_equal 0, text_marker.position
      assert_equal 0, byte_marker.position

      io.text_window.gets
      io.byte_window.read(3)

      io.text_window.seek(text_marker)
      io.byte_window.seek(byte_marker)
      assert_equal 0, io.text_window.pos
      assert_equal 0, io.byte_window.pos

      text_marker.release
      refute byte_marker.released?
      byte_marker.release
    end
  end

  describe "bounded temporary storage" do
    it "raises a releasable status instead of advancing or reporting end of file" do
      io = window(max_buffer_size: 6)

      marker = io.text_window.retain
      io.text_window.gets # "aβ\r\n" fills the 6-byte buffer almost fully
      io.byte_window.read(5) # the other window advances past the first line too

      error = assert_raises(Down::BufferFull) { io.text_window.gets }
      assert_match(/release a retained position/, error.message)
      assert_equal 5, io.text_window.pos
      assert_equal false, io.text_window.eof?

      marker.release

      assert_equal "正文", io.text_window.gets
      assert_equal SAMPLE_BYTES.bytesize, io.text_window.pos
    end

    it "discards only the prefix nobody needs after a position is released" do
      io = window(max_buffer_size: 6)

      marker = io.text_window.retain
      io.text_window.gets
      io.byte_window.read(5)
      assert_raises(Down::BufferFull) { io.text_window.gets }

      marker.release
      start, stop = io.buffered_range
      assert_equal 5, start
      assert_equal 6, stop

      assert_equal SAMPLE_BYTES.byteslice(5, SAMPLE_BYTES.bytesize - 5), io.byte_window.read
      assert_equal SAMPLE_BYTES.bytesize, io.byte_window.pos
    end

    it "never buffers more than the configured ceiling" do
      chunks = (1..20).map { |i| "line#{i}\n" }
      io = window(chunks: chunks, max_buffer_size: 12)
      io.byte_window.close # only the text window remains

      20.times do
        io.text_window.gets
        assert_operator io.buffered_bytes, :<=, 12
      end
    end

    it "retries the held-back chunk once space was freed" do
      chunks = ["abc\n", "def\n", "ghi\n"]
      io = window(chunks: chunks, max_buffer_size: 4)
      io.byte_window.close # closing a window releases its hold on the prefix

      marker = io.text_window.retain
      assert_equal "abc\n", io.text_window.gets
      assert_raises(Down::BufferFull) { io.text_window.gets }
      marker.release

      assert_equal "def\n", io.text_window.gets
      assert_equal "ghi\n", io.text_window.gets
    end
  end

  describe "truncated input" do
    it "keeps the real tail length and a re-checkable position" do
      io = window(chunks: ["a", "\xCE"]) # β cut after its first byte

      line = io.text_window.gets
      assert_equal "a\xCE".b, line.b
      assert_equal 2, io.text_window.pos
      assert_equal 2, io.bytes_read
      assert io.text_window.eof?

      marker = io.byte_window.retain
      io.byte_window.read(2)
      io.byte_window.seek(marker)
      assert_equal "a\xCE".b, io.byte_window.read
      assert_equal 2, io.byte_window.pos
      marker.release
    end
  end

  describe "lifecycle" do
    it "opens the upstream once and closes it only at the end" do
      io = window

      io.text_window.gets
      io.byte_window.read(4)

      assert_equal 1, @stream.open_count
      assert_equal 0, @stream.close_count

      io.text_window.close
      assert_equal 0, @stream.close_count
      assert io.text_window.closed?
      assert_equal false, io.byte_window.closed?

      assert_equal SAMPLE_BYTES.byteslice(4, SAMPLE_BYTES.bytesize - 4), io.byte_window.read
      io.close
      assert_equal 1, @stream.close_count
      assert_equal 1, io.upstream_close_count
    end

    it "keeps the other window working when one window is closed" do
      io = window

      io.byte_window.close
      assert_equal 0, @stream.close_count
      assert_equal "aβ\r\n", io.text_window.gets
      assert_equal 0, @stream.close_count

      assert_equal "正文", io.text_window.gets
      assert_nil io.text_window.gets
      assert_equal 1, @stream.close_count # fully consumed stream closes itself once

      io.close
      assert_equal 1, @stream.close_count # closing again doesn't double-close
    end

    it "allows markers to be released after the fanout was closed" do
      io = window
      marker = io.text_window.retain
      io.close
      marker.release
      assert marker.released?
    end

    it "fails further reads on a closed window" do
      io = window
      io.text_window.close

      assert_raises(IOError) { io.text_window.gets }
      assert_raises(IOError) { io.text_window.read(1) }
    end
  end

  describe "edge cases" do
    it "refuses to seek back to a position that was already discarded" do
      io = window(max_buffer_size: 6)
      io.byte_window.close

      marker = io.text_window.retain
      io.text_window.gets
      assert_raises(Down::BufferFull) { io.text_window.gets }
      marker.release
      io.text_window.gets

      assert_raises(IOError) { io.text_window.seek(0) }
    end

    it "supports readpartial with zero-length reads and EOFError" do
      io = window

      assert_equal "a".b, io.byte_window.readpartial(1)
      assert_equal "".b,  io.byte_window.readpartial(0)
      io.byte_window.read
      assert_raises(EOFError) { io.byte_window.readpartial(1) }
    end

    it "supports full reads with a buffer and returns nil past end of file" do
      io = window
      buffer = "".b

      data = io.byte_window.read(nil, buffer)
      assert_equal SAMPLE_BYTES, data
      assert_equal buffer.object_id, data.object_id
      assert_nil io.byte_window.read(1)

      text_buffer = "".dup
      text = io.text_window.read(nil, text_buffer)
      assert_equal "aβ\r\n正文", text
      assert_equal text_buffer.object_id, text.object_id
      assert_equal Encoding::UTF_8, text.encoding
    end

    it "honors a byte limit when reading lines from the byte window" do
      io = window

      assert_equal "a".b,   io.byte_window.gets(1)
      assert_equal "\xCE".b, io.byte_window.gets(1)
      assert_equal 2, io.byte_window.pos
    end

    it "runs the upstream close path once when chunk retrieval raises" do
      enumerator_closed = 0
      chunks = Enumerator.new do |yielder|
        begin
          yielder << "a\n"
          raise "boom"
        ensure
          enumerator_closed += 1
        end
      end
      io = Down::StreamWindow.new(chunks: chunks)

      assert_equal "a\n", io.text_window.gets
      error = assert_raises(RuntimeError) { io.text_window.gets }
      assert_equal "boom", error.message
      assert_equal 1, enumerator_closed
      assert_equal 1, io.upstream_close_count

      io.close
      assert_equal 1, io.upstream_close_count
    end

    it "is idempotent when closed more than once" do
      io = window
      io.close
      io.close

      assert_equal 1, io.upstream_close_count
      assert io.closed?
    end

    it "preserves invalid tail bytes verbatim on truncated input" do
      io = window(chunks: ["x", "\xE2", "\x82"])

      line = io.text_window.gets
      assert_equal "x\xE2\x82".b, line.b
      assert_equal Encoding::UTF_8, line.encoding
      assert_equal false, line.valid_encoding?
    end
  end

  describe "single-reader ChunkedIO" do
    it "still reads through the existing Down::ChunkedIO path" do
      io = Down::ChunkedIO.new(chunks: ["aβ\r\n".b, "正文".b].each, encoding: "utf-8")

      assert_equal "aβ\r\n", io.gets
      assert_equal 5, io.pos
      assert_equal "正文", io.read
      io.close
    end
  end

  describe "parity with a native StringIO" do
    require "stringio"

    CONTENT = "aβ\r\n正文\nsecond-line\rx--split--end".b
    LINE_ARGS = [[], ["\r"], ["--"], [nil, 2], ["\n", 4], [3]].freeze

    def sliced_window(content, slice_size)
      chunks = content.bytes.each_slice(slice_size).map { |bytes| bytes.pack("C*") }
      Down::StreamWindow.new(chunks: chunks.each)
    end

    LINE_ARGS.each do |args|
      [1, 2, 3, 5, 100].each do |slice_size|
        [false, true].each do |chomp|
          it "matches gets(#{args.map(&:inspect).join(", ")}, chomp: #{chomp}) at slice size #{slice_size}" do
            reference = StringIO.new(CONTENT.dup)
            window    = sliced_window(CONTENT, slice_size)

            loop do
              expected = reference.gets(*args, chomp: chomp)
              actual   = window.text_window.gets(*args, chomp: chomp)

              if expected.nil?
                assert_nil actual
                break
              end

              assert_equal expected.b, actual.b
              assert_equal reference.pos, window.text_window.pos
            end

            assert_equal reference.eof?, window.text_window.eof?
            window.close
          end
        end
      end
    end
  end
end
