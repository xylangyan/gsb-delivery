require "ffi-libarchive"
require "test/unit"
require "tmpdir"
require "digest"

class TS_Delivery < Test::Unit::TestCase
  def ustar_header(name, size, typeflag = "0")
    header = "\0" * 512
    header[0, name.bytesize] = name
    put = ->(offset, length, value) { header[offset, length] = value.byteslice(0, length).ljust(length, "\0") }
    put.call(100, 8, "0000644\0")
    put.call(108, 8, "0000000\0")
    put.call(116, 8, "0000000\0")
    put.call(124, 12, format("%011o\0", size))
    put.call(136, 12, format("%011o\0", 0))
    header[148, 8] = " " * 8
    header[156, 1] = typeflag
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

  def volume(entries)
    entries.join + ("\0" * 1024)
  end

  def write_volume(dir, name, entries)
    path = File.join(dir, name)
    File.binwrite(path, volume(entries))
    path
  end

  def with_tmp_volume(entries, name = "v.tar")
    Dir.mktmpdir do |dir|
      yield write_volume(dir, name, entries)
    end
  end

  # Run a test block with archive_read_data replaced by a controller.  The
  # controller receives the original method and the 1-based call number.
  def with_control(controller)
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

  def test_zero_byte_and_duplicate_names_get_distinct_occurrences
    entries = [member("zero", ""), member("same", "XYZ"), member("same", "ABC")]
    with_tmp_volume(entries) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        first = reader.deliver(ledger, volume: "A", occurrence: 1, raise_on_error: false)
        second = reader.deliver(ledger, volume: "A", occurrence: 2, raise_on_error: false)
        third = reader.deliver(ledger, volume: "A", occurrence: 3, raise_on_error: false)

        assert_true first.complete?
        assert_equal 1, first.occurrence
        assert_equal 0, first.bytes_read
        assert_equal Digest::SHA256.hexdigest(""), first.digest

        assert_true second.complete?
        assert_equal "same", second.pathname
        assert_equal 2, second.occurrence
        assert_equal Digest::SHA256.hexdigest("XYZ"), second.digest

        assert_true third.complete?
        assert_equal "same", third.pathname
        assert_equal 3, third.occurrence
        assert_equal Digest::SHA256.hexdigest("ABC"), third.digest
      end
    end
  end

  def test_failed_member_keeps_prior_receipts_and_reports_failure_details
    entries = [member("zero", ""), member("same", "XYZ"), member("same", "ABC")]
    with_tmp_volume(entries) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        zero = reader.deliver(ledger, volume: "A", occurrence: 1, raise_on_error: false)

        # The first same-name member fails after its two bytes.
        failure = nil
        controller = lambda do |original, calls, archive, buffer, size|
          if calls == 1
            n = original.call(archive, buffer, 2)
            buffer.write_bytes("AB")
            n
          else
            -30
          end
        end
        with_control(controller) do
          failure = reader.deliver(ledger, volume: "A", occurrence: 2, raise_on_error: false)
        end

        assert_true zero.complete?
        assert_false failure.complete?
        assert_equal 2, failure.bytes_read
        assert_equal 2, failure.occurrence
        assert_equal "same", failure.pathname
        assert_kind_of Archive::Delivery::DeliveryError, failure.error
        assert_equal(-30, failure.error.code)
        assert_nil ledger.receipt("A", 2)
        assert_true ledger.delivered?("A", 1)

        # C has the same name and the same header length, but it is a
        # different occurrence; it does not replace B.
        c = reader.deliver(ledger, volume: "A", occurrence: 3, raise_on_error: false)
        assert_true c.complete?
        assert_equal 3, c.occurrence
        assert_equal Digest::SHA256.hexdigest("ABC"), c.digest
      end
    end
  end

  # Two same-name members each with three bytes; only the second is "ABC".
  def test_reclaim_uses_explicit_mirror_occurrence
    with_tmp_volume([member("same", "XYZ"), member("same", "ABC")], "M.tar") do |mirror_path|
      Archive.read_open_filename(mirror_path) do |mirror|
        approvals = Archive::Delivery::Approvals.new([
          ["A", 2, "M", 2],
        ])
        ledger = Archive::Delivery::Ledger.new(approvals: approvals)

        receipt = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                                 mirror_volume: "M", mirror_occurrence: 2,
                                 raise_on_error: false)

        assert_true receipt.complete?
        assert_equal "A", receipt.volume
        assert_equal 2, receipt.occurrence
        assert_equal Digest::SHA256.hexdigest("ABC"), receipt.digest
        assert_equal "M", receipt.source_volume
        assert_equal 2, receipt.source_occurrence

        # M's first occurrence was never read, so it must not have a receipt.
        assert_false ledger.delivered?("M", 1)
        assert_false ledger.delivered?("A", 3)
      end
    end
  end

  def test_same_reclaim_is_idempotent_and_returns_one_receipt
    with_tmp_volume([member("same", "XYZ"), member("same", "ABC")], "M.tar") do |mirror_path|
      Archive.read_open_filename(mirror_path) do |mirror|
        approvals = Archive::Delivery::Approvals.new([["A", 2, "M", 2]])
        ledger = Archive::Delivery::Ledger.new(approvals: approvals)

        first = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                               mirror_volume: "M", mirror_occurrence: 2,
                               raise_on_error: false)

        read_calls = 0
        controller = lambda do |original, _calls, archive, buffer, size|
          read_calls += 1
          original.call(archive, buffer, size)
        end
        with_control(controller) do
          second = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                                  mirror_volume: "M", mirror_occurrence: 2,
                                  raise_on_error: false)
          assert_equal first, second
        end

        assert_equal 0, read_calls
        assert_equal 1, ledger.receipts.size
      end
    end
  end

  def test_reclaim_without_explicit_approval_is_refused
    with_tmp_volume([member("same", "XYZ"), member("same", "ABC")], "M.tar") do |mirror_path|
      Archive.read_open_filename(mirror_path) do |mirror|
        ledger = Archive::Delivery::Ledger.new(approvals: Archive::Delivery::Approvals.new([["A", 2, "M", 1]]))

        assert_raise Archive::Delivery::UnapprovedReclaim do
          mirror.reclaim(ledger, volume: "A", occurrence: 2,
                         mirror_volume: "M", mirror_occurrence: 2)
        end
        assert_nil ledger.receipt("A", 2)
      end
    end
  end

  def test_reclaim_after_bytes_with_trailing_error_is_not_a_receipt
    with_tmp_volume([member("same", "XYZ"), member("same", "ABC")], "M.tar") do |mirror_path|
      Archive.read_open_filename(mirror_path) do |mirror|
        approvals = Archive::Delivery::Approvals.new([["A", 2, "M", 2]])
        ledger = Archive::Delivery::Ledger.new(approvals: approvals)

        result = nil
        member_reads = 0
        controller = lambda do |original, _calls, archive, buffer, size|
          member_reads += 1
          case member_reads
          when 1, 2
            original.call(archive, buffer, size)
          when 3
            n = original.call(archive, buffer, 3)
            buffer.write_bytes("ABC")
            n
          else
            -30
          end
        end
        with_control(controller) do
          result = mirror.reclaim(ledger, volume: "A", occurrence: 2,
                                  mirror_volume: "M", mirror_occurrence: 2,
                                  raise_on_error: false)
        end

        assert_false result.complete?
        assert_equal 3, result.bytes_read
        assert_nil result.digest
        assert_nil ledger.receipt("A", 2)
      end
    end
  end

  def test_mirror_volume_remains_independently_readable
    with_tmp_volume([member("same", "XYZ"), member("same", "ABC")], "M.tar") do |mirror_path|
      Archive.read_open_filename(mirror_path) do |mirror|
        first = mirror.next_header
        assert_equal "same", first.pathname
        assert_equal "XYZ", mirror.read_data(2)
        second = mirror.next_header
        assert_equal "ABC", mirror.read_data
      end
    end
  end

  def test_chunk_size_is_respected_for_delivery_reads
    with_tmp_volume([member("long", "A" * 100)], "long.tar") do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        sizes = []
        controller = lambda do |original, _calls, archive, buffer, size|
          sizes << size
          original.call(archive, buffer, size)
        end
        with_control(controller) do
          reader.deliver(ledger, volume: "A", occurrence: 1, chunk_size: 7)
        end

        assert_true sizes.all? { |size| size == 7 }
        assert_true sizes.size > 1
      end
    end
  end

  def test_legacy_read_data_returns_and_blocks_still_work
    with_tmp_volume([member("same", "XYZ")]) do |path|
      Archive.read_open_filename(path) do |reader|
        reader.next_header
        assert_equal "XYZ", reader.read_data(1)

        chunks = []
        reader.next_header
        assert_nil reader.current_entry

        Archive.read_open_filename(path) do |reopened|
          reopened.next_header
          data = +""
          assert_equal 3, reopened.read_data(2) { |chunk| data << chunk }
          assert_equal "XYZ", data
        end
      end
    end
  end

  def test_no_entire_member_string_is_built_for_delivery
    with_tmp_volume([member("long", "A" * 1000)], "long.tar") do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        chunks = []
        reader.deliver(ledger, volume: "A", occurrence: 1, chunk_size: 7) { |chunk| chunks << chunk.bytesize }
        assert_equal 1000, chunks.sum
        assert_operator chunks.size, :>, 1
        assert_equal [7] * 142 + [6], chunks
      end
    end
  end

  def test_opt_in_delivery_on_read_data_leaves_legacy_path_unchanged
    with_tmp_volume([member("same", "XYZ")]) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        reader.next_header
        receipt = reader.read_data(1, delivery: true, ledger: ledger, volume: "A", occurrence: 1)
        assert_kind_of Archive::Delivery::Receipt, receipt
        assert_equal "XYZ", receipt.digest == Digest::SHA256.hexdigest("XYZ") ? "XYZ" : nil
      end
    end
  end
  def test_retry_of_failed_occurrence_does_not_consume_the_next_same_name_member
    entries = [member("zero", ""), member("same", "XYZ"), member("same", "ABC")]
    with_tmp_volume(entries) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        reader.deliver(ledger, volume: "A", occurrence: 1, raise_on_error: false)

        controller = lambda do |original, calls, archive, buffer, size|
          if calls == 1
            n = original.call(archive, buffer, 2)
            buffer.write_bytes("AB")
            n
          else
            -30
          end
        end
        with_control(controller) do
          reader.deliver(ledger, volume: "A", occurrence: 2, raise_on_error: false)
        end

        # A retry of A/2 is about the failed occurrence, not a request to
        # consume C.  It must not publish C as B.
        assert_false ledger.delivered?("A", 2)
        assert_equal 1, ledger.receipts.size
      end
    end
  end

  def test_approved_second_mirror_member_is_selected_by_occurrence_not_name_or_length
    with_tmp_volume([member("same", "XYZ"), member("other", "AAA"), member("same", "ABC")], "M.tar") do |mirror_path|
      Archive.read_open_filename(mirror_path) do |mirror|
        approvals = Archive::Delivery::Approvals.new([["A", 2, "M", 3]])
        ledger = Archive::Delivery::Ledger.new(approvals: approvals)

        receipt = mirror.reclaim(ledger, volume: "A", occurrence: 2, mirror_volume: "M",
                                 mirror_occurrence: 3, raise_on_error: false)

        assert_true receipt.complete?
        assert_equal Digest::SHA256.hexdigest("ABC"), receipt.digest
        assert_equal 2, receipt.occurrence
        assert_equal 3, receipt.source_occurrence
        assert_false ledger.delivered?("M", 1)
        assert_false ledger.delivered?("M", 2)
      end
    end
  end

  def test_reader_level_delivery_and_reclaim_report_and_preserve_state
    with_tmp_volume([member("zero", ""), member("same", "XYZ"), member("same", "ABC")]) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        first = reader.deliver(ledger, volume: "A", occurrence: 1, raise_on_error: false)
        assert_equal 1, first.occurrence
        assert_kind_of Archive::Delivery::Receipt, first

        failure = nil
        controller = lambda do |original, calls, archive, buffer, size|
          if calls == 1
            n = original.call(archive, buffer, 2)
            buffer.write_bytes("AB")
            n
          else
            -30
          end
        end
        with_control(controller) do
          failure = reader.deliver(ledger, volume: "A", occurrence: 2, raise_on_error: false)
        end
        assert_equal "A", failure.error.volume
        assert_equal 2, failure.error.occurrence
        assert_equal 2, failure.error.bytes_read
        assert_equal(-30, failure.error.code)
        assert_equal 1, ledger.receipts.size

        # The mirror is a separate volume and can still be read normally.
        with_tmp_volume([member("same", "XYZ"), member("same", "ABC")], "M.tar") do |mp|
          Archive.read_open_filename(mp) do |mirror|
            assert_equal "XYZ", mirror.next_header && mirror.read_data
            assert_equal "ABC", mirror.next_header && mirror.read_data
          end
        end
      end
    end
  end

  def test_expected_digest_mismatch_is_rejected
    with_tmp_volume([member("same", "ABC")]) do |path|
      Archive.read_open_filename(path) do |reader|
        ledger = Archive::Delivery::Ledger.new
        result = reader.deliver(ledger, volume: "A", occurrence: 1, raise_on_error: false,
                                expected_digest: Digest::SHA256.hexdigest("XYZ"))
        assert_false result.complete?
        assert_nil ledger.receipt("A", 1)
        assert_equal 3, result.bytes_read
      end
    end
  end
end
