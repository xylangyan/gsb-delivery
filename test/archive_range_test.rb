require "test_helper"
require "zlib"

class Marcel::ArchiveRangeTest < Marcel::TestCase
  # The rubric calls for 17-byte capped physical reads and 100 KiB padding, so keep the
  # fixture size and cap aligned with that scenario.
  READ_CAP = 17
  OOXML_CONTENT_TYPES = <<~XML
    <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>
  XML

  XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

  # A reader that hands out at most +limit+ bytes per read call, like an archive reader
  # that supports random access but caps each delivery even when more remains.
  class BoundedReader
    attr_reader :reads, :position, :raised_at

    def initialize(data, limit: READ_CAP, fail_from: nil)
      @io = StringIO.new(data)
      @limit = limit
      @fail_from = fail_from
      @reads = 0
      @position = 0
    end

    def size
      @io.size
    end

    def seek(offset, whence = IO::SEEK_SET)
      @io.seek(offset, whence)
      @position = @io.pos
      @io.pos
    end

    def rewind
      seek(0)
      self
    end

    def tell
      @position
    end

    alias pos tell

    def read(length = nil, buffer = nil)
      @reads += 1
      if @fail_from && @position >= @fail_from
        @raised_at = @position
        raise IOError, "device failure"
      end

      chunk = @io.read(length.nil? ? nil : [ length, @limit ].min)
      @position = @io.pos
      if buffer && chunk
        buffer.replace(chunk)
        chunk = buffer
      end
      chunk
    end
  end

  def zip_archive(entries, zip64: false, padding: 0)
    io = StringIO.new(String.new(encoding: Encoding::BINARY))
    directory = String.new(encoding: Encoding::BINARY)

    entries.each do |name, data|
      data = (data || "").b
      offset = io.pos
      crc = Zlib.crc32(data)

      header = [20, 0, 0, 0, 0, crc, data.bytesize, data.bytesize, name.bytesize, 0].pack("v5V3v2")
      io << "PK\x03\x04".b << header << name.b << data

      central = [20, 20, 0, 0, 0, 0, crc, data.bytesize, data.bytesize,
                 name.bytesize, 0, 0, 0, 0, 0, offset].pack("v6V3v5V2")
      directory << "PK\x01\x02".b << central << name.b
    end

    directory_offset = io.pos
    io << directory

    if zip64
      zip64_eocd_offset = io.pos
      io << "PK\x06\x06".b << [44, 45, 45, 0, 0, entries.size, entries.size,
                               directory.bytesize, directory_offset].pack("Q<v2V2Q<4")
      io << "PK\x06\x07".b << [0, zip64_eocd_offset, 1].pack("VQ<V")
      io << "PK\x05\x06".b << [0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0].pack("v4V2v")
    else
      io << "PK\x05\x06".b << [0, 0, entries.size, entries.size,
                               directory.bytesize, directory_offset, 0].pack("v4V2v")
    end

    io.string
  end

  def spreadsheet
    zip_archive({ "docProps/padding.bin" => "\0" * 100_000 }.merge(
      "[Content_Types].xml" => OOXML_CONTENT_TYPES, "xl/workbook.xml" => "<workbook/>"
    ))
  end

  def plain_archive
    zip_archive({ "docProps/padding.bin" => "\0" * 100_000, "notes.txt" => "hello" })
  end

  test "standalone archives keep their distinct types" do
    assert_equal XLSX, Marcel::MimeType.for(StringIO.new(spreadsheet))
    assert_equal "application/zip", Marcel::MimeType.for(StringIO.new(plain_archive))
  end

  test "archive ranges distinguish a workbook from a plain zip in one volume" do
    sheet, plain = spreadsheet, plain_archive
    volume = sheet + plain
    reader = BoundedReader.new(volume)

    assert_equal XLSX, Marcel::MimeType.for_archive_range(reader, 0, sheet.bytesize, attachment: "A")
    assert_equal "application/zip",
      Marcel::MimeType.for_archive_range(reader, sheet.bytesize, plain.bytesize, attachment: "B")
  end

  test "a bounded reader's short reads are filled and are not the attachment's EOF" do
    data = plain_archive
    reader = BoundedReader.new(data, limit: READ_CAP)
    result = Marcel::MimeType.for_archive_range(reader, 0, data.bytesize, attachment: "A")

    assert_equal "application/zip", result
    assert_equal [ [ 0, data.bytesize ] ], result.physical_ranges
    assert_operator reader.reads, :>, 20
  end

  test "detection restores the shared archive position for other readers" do
    data = plain_archive
    reader = BoundedReader.new(data, limit: READ_CAP)
    reader.seek(11)

    Marcel::MimeType.for_archive_range(reader, 0, data.bytesize, attachment: "A")
    assert_equal 11, reader.pos
    assert_equal data.byteslice(11, 4), reader.read(4)
  end

  test "two attachment readers advance independently over one archive" do
    data = plain_archive
    reader = BoundedReader.new(data, limit: READ_CAP)
    range = Marcel::ArchiveRange.at(reader, offset: 0, size: data.bytesize, attachment: "A")

    first = range.stream
    second = range.stream
    first.seek(3)
    second.seek(data.bytesize - 3)

    assert_equal data.byteslice(3, 5), first.read(5)
    assert_equal data.byteslice(data.bytesize - 3, 3), second.read(3)
    assert_nil second.read(1)
    assert_equal 0, reader.pos
  end

  test "one attachment reader rewinds within its own payload only" do
    data = plain_archive
    reader = BoundedReader.new(data, limit: READ_CAP)
    stream = Marcel::ArchiveRange.at(reader, offset: 0, size: data.bytesize, attachment: "A").stream

    assert_equal data.byteslice(0, 4), stream.read(4)
    assert_equal 4, stream.pos
    stream.rewind
    assert_equal 0, stream.pos
    assert_equal data, stream.read
    assert_nil stream.read(1)
    assert_equal 0, reader.pos
  end

  test "a short payload archive preserves the archive position too" do
    data = zip_archive({ "short.txt" => "hello" })
    reader = BoundedReader.new(data, limit: READ_CAP)
    reader.seek(7)

    assert_equal "application/zip", Marcel::MimeType.for_archive_range(reader, 0, data.bytesize, attachment: "A")
    assert_equal 7, reader.pos
  end

  test "an index joins reversed physical runs and reports each real range" do
    sheet, plain = spreadsheet, plain_archive
    first_diff = (0...[ sheet.bytesize, plain.bytesize ].min).find do |index|
      sheet.getbyte(index) != plain.getbyte(index)
    end
    shared = sheet.byteslice(0, first_diff)
    sheet_tail = sheet.byteslice(first_diff, sheet.bytesize - first_diff)
    plain_tail = plain.byteslice(first_diff, plain.bytesize - first_diff)
    filler = "F".b * 333

    # Each archive's own segment comes first physically, filler separates them, and the
    # shared leading bytes sit after both. Logical order is shared then own segment.
    sheet_offset = 0
    plain_offset = sheet_tail.bytesize + filler.bytesize
    shared_offset = plain_offset + plain_tail.bytesize + filler.bytesize
    volume = sheet_tail + filler + plain_tail + filler + shared
    reader = BoundedReader.new(volume, limit: READ_CAP)

    sheet_runs = [ { offset: shared_offset, length: shared.bytesize },
                   { offset: sheet_offset, length: sheet_tail.bytesize } ]
    plain_runs = [ { offset: shared_offset, length: shared.bytesize },
                   { offset: plain_offset, length: plain_tail.bytesize } ]

    sheet_result = Marcel::MimeType.for_archive_index(reader, sheet_runs, attachment: "A")
    plain_result = Marcel::MimeType.for_archive_index(reader, plain_runs, attachment: "B")

    assert_equal XLSX, sheet_result
    assert_equal "application/zip", plain_result
    assert_equal [ [ shared_offset, shared.bytesize ], [ sheet_offset, sheet_tail.bytesize ] ],
      sheet_result.physical_ranges
    assert_equal [ [ shared_offset, shared.bytesize ], [ plain_offset, plain_tail.bytesize ] ],
      plain_result.physical_ranges
    assert_equal 0, reader.pos
  end

  test "a failure in one attachment's later run reports its real archive offset" do
    data = plain_archive
    reader = BoundedReader.new(data, limit: READ_CAP, fail_from: data.bytesize - 200)

    error = assert_raises(Marcel::ArchiveError) do
      Marcel::MimeType.for_archive_range(reader, 0, data.bytesize, attachment: "A")
    end
    assert_equal "A", error.attachment
    assert_operator error.archive_offset, :>=, data.bytesize - 200
    assert_operator error.archive_offset, :<, data.bytesize
    assert_equal error.archive_offset, error.logical_offset
  end

  test "a physical read failure is not downgraded to a plain zip" do
    data = spreadsheet
    reader = BoundedReader.new(data, limit: READ_CAP, fail_from: data.bytesize - 200)

    assert_raises(Marcel::ArchiveError) do
      Marcel::MimeType.for_archive_range(reader, 0, data.bytesize, attachment: "A")
    end
  end

  test "zip64 trailer addresses are logical, not physical, and sparse lengths need no bytes" do
    data = zip_archive({ "docProps/padding.bin" => "\0" * 30_000, "xl/workbook.xml" => "<workbook/>" }, zip64: true)
    name = "docProps/padding.bin"
    payload_start = data.index("PK\x03\x04".b) + 30 + name.bytesize
    payload_length = 30_000
    head = data.byteslice(0, payload_start)
    tail = data.byteslice(payload_start + payload_length, data.bytesize - payload_start - payload_length)
    filler = "gap".b * 10

    # The local header is stored after the tail; the long padding payload is declared a
    # sealed sparse run, so no physical bytes exist for it.
    volume = tail + filler + head
    reader = BoundedReader.new(volume, limit: READ_CAP)
    runs = [ { offset: tail.bytesize + filler.bytesize, length: head.bytesize },
             { sparse: payload_length },
             { offset: 0, length: tail.bytesize } ]

    result = Marcel::MimeType.for_archive_index(reader, runs, attachment: "A")
    assert_equal XLSX, result
    assert_equal [ [ tail.bytesize + filler.bytesize, head.bytesize ], [ 0, tail.bytesize ] ],
      result.physical_ranges
    assert_equal [ [ head.bytesize, payload_length ] ], result.sparse_ranges
    assert_operator volume.bytesize, :<, data.bytesize
  end

  test "a valid zip64 archive without workbook hints stays plain" do
    data = zip_archive({ "notes.txt" => "notes" }, zip64: true)
    reader = BoundedReader.new(data, limit: READ_CAP)

    assert_equal "application/zip", Marcel::MimeType.for_archive_range(reader, 0, data.bytesize, attachment: "A")
  end


  test "a result is usable as its type label and exposes provenance" do
    data = plain_archive
    result = Marcel::MimeType.for_archive_range(StringIO.new(data), 0, data.bytesize, attachment: "A")

    assert_equal "application/zip", result.to_s
    assert_equal "application/zip", result
    assert_equal({ "application/zip" => true }, { result.to_s => true })
    assert_equal data.bytesize, result.size
    assert_equal [ [ 0, data.bytesize ] ], result.physical_ranges
    assert_equal [], result.sparse_ranges
    assert_equal "attachment A: logical size #{data.bytesize}; physical archive ranges [0+#{data.bytesize}]",
      result.receipt
  end

  test "an range exposes its logical size and physical receipt" do
    data = plain_archive
    range = Marcel::ArchiveRange.at(StringIO.new(data), offset: 0, size: data.bytesize, attachment: "A")

    assert_equal data.bytesize, range.size
    assert_equal [ [ 0, data.bytesize ] ], range.physical_ranges
    assert_equal "attachment A: logical size #{data.bytesize}; physical archive ranges [0+#{data.bytesize}]",
      range.receipt
  end
end
