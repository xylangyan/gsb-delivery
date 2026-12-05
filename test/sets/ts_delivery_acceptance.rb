require "ffi-libarchive"
require "test/unit"
require "tmpdir"
require "digest"

class TS_DeliveryAcceptance < Test::Unit::TestCase
  def ustar_header(name, size)
    header = "\0" * 512
    header[0, name.bytesize] = name
    put = ->(offset, length, value) { header[offset, length] = value.byteslice(0, length).ljust(length, "\0") }
    put.call(100, 8, "0000644\0")
    put.call(108, 8, "0000000\0")
    put.call(116, 8, "0000000\0")
    put.call(124, 12, format("%011o\0", size))
    put.call(136, 12, format("%011o\0", 0))
    header[148, 8] = " " * 8
    header[156, 1] = "0"
    put.call(257, 6, "ustar\0")
    put.call(263, 2, "00")
    put.call(265, 32, "root")
    put.call(297, 32, "root")
    put.call(329, 8, "0000000\0")
    put.call(337, 8, "0000000\0")
    put.call(148, 8, format("%06o\0 ", header.bytes.sum))
    header
  end

  def member(name, data)
    ustar_header(name, data.bytesize) + data + ("\0" * ((512 - data.bytesize % 512) % 512))
  end

  def volume(parts)
    parts.join + "\0" * 1024
  end

  def with_file(parts)
    Dir.mktmpdir do |dir|
      path = File.join(dir, "v.tar")
      File.binwrite(path, volume(parts))
      yield path
    end
  end

  def with_stub(controller)
    original = Archive::C.method(:archive_read_data)
    calls = 0
    replacement = lambda do |archive, buffer, size|
      calls += 1
      controller.call(original, calls, archive, buffer, size)
    end
    Archive::C.singleton_class.send(:define_method, :archive_read_data, replacement)
    yield
  ensure
    Archive::C.singleton_class.send(:define_method, :archive_read_data, original)
  end

  def test_source_a_b_fails_after_ab_and_c_cannot_substitute
    with_file([member("zero", ""), member("same", "XYZ"), member("same", "ABC")]) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        zero = reader.deliver(ledger, volume: "A", occurrence: 1, raise_on_error: false)
        assert_equal 0, zero.bytes_read
        assert_equal Digest::SHA256.hexdigest(""), zero.digest

        bad = nil
        controller = lambda do |original, calls, archive, buffer, size|
          if calls == 1
            n = original.call(archive, buffer, 2)
            buffer.write_bytes("AB")
            n
          else
            -30
          end
        end
        with_stub(controller) do
          bad = reader.deliver(ledger, volume: "A", occurrence: 2, raise_on_error: false)
        end
        assert_false bad.complete?
        assert_equal 2, bad.bytes_read
        assert_equal 2, bad.occurrence
        assert_equal "A", bad.error.volume
        assert_equal 2, bad.error.occurrence
        assert_equal 2, bad.error.bytes_read
        assert_equal(-30, bad.error.code)

        # C, same name and same header length, is occurrence 3, not a replay
        # of A/2.  The failure stays associated with A/2.
        c = reader.deliver(ledger, volume: "A", occurrence: 3, raise_on_error: false)
        assert_equal 3, c.occurrence
        assert_equal Digest::SHA256.hexdigest("ABC"), c.digest
        assert_equal zero, ledger.receipt("A", 1)
        assert_nil ledger.receipt("A", 2)
      end
    end
  end

  def test_reclaim_second_mirror_occurrence_and_retry_is_idempotent
    with_file([member("same", "XYZ"), member("same", "ABC")]) do |path|
      Archive.read_open_filename(path) do |mirror|
        ledger = Archive::Delivery::Ledger.new(
          approvals: [["A", 2, "M", 2]]
        )
        first = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                               mirror_volume: "M", mirror_occurrence: 2,
                               raise_on_error: false)
        assert_true first.complete?
        assert_equal "A", first.volume
        assert_equal 2, first.occurrence
        assert_equal "M", first.source_volume
        assert_equal 2, first.source_occurrence
        assert_equal Digest::SHA256.hexdigest("ABC"), first.digest
        assert_false ledger.delivered?("M", 1)
        assert_false ledger.delivered?("A", 3)

        reads = 0
        controller = lambda do |original, _calls, archive, buffer, size|
          reads += 1
          original.call(archive, buffer, size)
        end
        with_stub(controller) do
          second = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                                  mirror_volume: "M", mirror_occurrence: 2,
                                  raise_on_error: false)
          assert_equal first, second
        end
        assert_equal 0, reads
        assert_equal 1, ledger.receipts.size
      end
    end
  end

  def test_reclaim_after_full_length_still_fails_on_trailing_error
    with_file([member("same", "XYZ"), member("same", "ABC")]) do |path|
      Archive.read_open_filename(path) do |mirror|
        ledger = Archive::Delivery::Ledger.new(approvals: [["A", 2, "M", 2]])
        member_reads = 0
        result = nil
        controller = lambda do |original, _calls, archive, buffer, size|
          member_reads += 1
          if member_reads <= 2
            original.call(archive, buffer, size)
          elsif member_reads == 3
            n = original.call(archive, buffer, 3)
            buffer.write_bytes("ABC")
            n
          else
            -30
          end
        end
        with_stub(controller) do
          result = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                                  mirror_volume: "M", mirror_occurrence: 2,
                                  raise_on_error: false)
        end
        assert_false result.complete?
        assert_equal 3, result.bytes_read
        assert_nil result.digest
        assert_nil ledger.receipt("A", 2)
        assert_false ledger.delivered?("A", 2)
      end
    end
  end

  def test_mirror_reads_its_own_members_normally
    with_file([member("same", "XYZ"), member("same", "ABC")]) do |path|
      Archive.read_open_filename(path) do |mirror|
        entry = mirror.next_header
        assert_equal "same", entry.pathname
        assert_equal "XYZ", mirror.read_data(1)
        entry = mirror.next_header
        assert_equal "ABC", mirror.read_data
      end
    end
  end
end
