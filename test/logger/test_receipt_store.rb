# coding: UTF-8
# frozen_string_literal: true
require 'logger'
require 'tempfile'
require 'tmpdir'
require 'json'

class TestReceiptStore < Test::Unit::TestCase
  def setup
    @root = Dir.mktmpdir("logger-receipts")
    @logfile = File.join(@root, "app.log")
    @receipt_dir = File.join(@root, "receipts")
  end

  def teardown
    FileUtils.remove_entry(@root) if File.directory?(@root)
  end

  def device(writer: "ep-a", **options)
    Logger::LogDevice.new(
      @logfile,
      receipt_dir: @receipt_dir,
      writer_code: writer,
      skip_header: true,
      **options
    )
  end

  def store(writer: "inspector")
    Logger::ReceiptStore.new(@receipt_dir, writer: writer)
  end

  def test_every_write_is_registered_then_confirmed
    logdev = device
    logdev.write("first line\n")
    logdev.write("second line\n")
    logdev.close

    records = store.fold.values
    assert_equal 2, records.size
    assert records.all? { |r| r.state == "confirmed" }
    assert records.all? { |r| r.writer == "ep-a" }
    assert_equal "first line\nsecond line\n", File.binread(@logfile)
  end

  def test_received_line_reads_back_complete_with_multibyte
    logdev = device
    logdev.write("中文日志 line one\n".dup.force_encoding("UTF-8"))
    logdev.write("plain line two\n")
    logdev.close

    ledger = store
    line0, enc0, valid0 = ledger.join_line(0)
    line1, _enc1, valid1 = ledger.join_line(1)
    assert valid0
    assert valid1
    assert_equal "中文日志 line one\n", line0.force_encoding(enc0)
    assert_equal "plain line two\n", line1
  end

  def test_multibyte_character_split_across_received_fragments
    logdev = device
    full = "中文\n".dup.force_encoding("UTF-8")
    head = full.b.byteslice(0, 1).force_encoding("UTF-8")
    tail = full.b.byteslice(1, full.bytesize - 1).force_encoding("UTF-8")
    logdev.write(head)
    logdev.write(tail)
    logdev.close

    ledger = store
    records = ledger.fold.values.sort_by(&:id)
    assert records.first.partial_multibyte
    joined, enc, valid = ledger.join_line(0)
    assert valid
    assert_equal "中文\n", joined.force_encoding(enc)
  end

  def test_binary_garbage_is_not_marked_as_partial_character
    logdev = device
    logdev.write("\xFF\xFE".b)
    logdev.close
    record = store.fold.values.first
    refute record.partial_multibyte
    assert_equal "ASCII-8BIT", record.encoding
  end

  def test_new_bytes_are_attributed_to_each_endpoint
    first = device(writer: "ep-old")
    first.write("old-1\n")
    first.write("old-2\n")
    first.close

    second = device(writer: "ep-new")
    second.write("new-1\n")
    second.close

    report = store.recover!
    assert_equal 12, report.new_bytes_per_writer["ep-old"]
    assert_equal 6, report.new_bytes_per_writer["ep-new"]
    assert(report.receipts.values.all? { |r| ["ep-old", "ep-new"].include?(r.writer) })
  end

  def test_new_endpoint_queues_while_old_endpoint_is_unacknowledged
    ledger = Logger::ReceiptStore.new(@receipt_dir, writer: "ep-old")
    FileUtils.touch(@logfile)
    inode = File.stat(@logfile).ino
    ledger.register_pending(
      path: @logfile, inode: inode, offset: 0,
      bytes: "old-pending\n".b, line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )

    new_device = device(writer: "ep-new")
    new_device.write("new line\n")
    queued = new_device.receipts.fold.values.select { |r| r.state == "queued" }
    assert_equal 1, queued.size
    assert_equal "", File.binread(@logfile)

    old_record = new_device.receipts.fold.values.find { |r| r.writer == "ep-old" }
    File.binwrite(@logfile, "old-pending\n")
    new_device.receipts.confirm(old_record.id, fsync_offset: 12)
    new_device.reopen

    states = new_device.receipts.fold.values.map { |r| [r.writer, r.state] }
    assert_include states, ["ep-old", "confirmed"]
    assert_include states, ["ep-new", "confirmed"]
    assert_equal "old-pending\nnew line\n", File.binread(@logfile)
    new_device.close
  end

  def test_suspect_tail_blocks_other_endpoints_from_overwriting
    logdev = device(writer: "ep-old")
    safe = logdev.receipts.register_pending(
      path: @logfile, inode: logdev.dev.stat.ino, offset: 0,
      bytes: "safe\n".b, line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )
    logdev.dev.write("safe\n")
    logdev.dev.flush
    logdev.receipts.confirm(safe, fsync_offset: 5)

    bad = logdev.receipts.register_pending(
      path: @logfile, inode: logdev.dev.stat.ino, offset: 5,
      bytes: "tail".b, line_no: 1, line_seq: 0, write_no: 2,
      encoding: "UTF-8", valid_encoding: true
    )
    logdev.receipts.error!(bad, position: 0, message: "EIO before confirm")
    logdev.close

    other = device(writer: "ep-new")
    other.write("must wait\n")
    assert other.receipts.fold.values.any? { |r| r.state == "queued" }
    assert_equal "safe\n", File.binread(@logfile)
    other.close
  end

  def test_recovery_reports_earliest_error_and_keeps_proven_bytes
    logdev = device(writer: "ep-old")
    good = logdev.receipts.register_pending(
      path: @logfile, inode: logdev.dev.stat.ino, offset: 0,
      bytes: "safe prefix\n".b, line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )
    logdev.dev.write("safe prefix\n")
    logdev.dev.flush
    logdev.receipts.confirm(good, fsync_offset: logdev.dev.stat.size)

    bad = logdev.receipts.register_pending(
      path: @logfile, inode: logdev.dev.stat.ino, offset: logdev.dev.stat.size,
      bytes: "broken tail".b, line_no: 1, line_seq: 0, write_no: 2,
      encoding: "UTF-8", valid_encoding: true
    )
    logdev.dev.write("broken")
    logdev.dev.flush
    logdev.receipts.error!(bad, position: 6, message: "EIO between write and confirm")
    logdev.close

    report = store.recover!
    assert_equal 6, report.earliest_error_position
    assert_include report.suspects, bad
    assert_equal "safe prefix\nbroken", File.binread(@logfile)
    reason = report.unexported["ep-old"].find { |entry| entry["id"] == bad }["reason"]
    assert_match(/cannot be proven/, reason)

    report_file = Dir.glob(File.join(@receipt_dir, "reports", "*.json")).first
    payload = JSON.parse(File.read(report_file))
    assert payload.key?("earliest_error_position")
    assert payload.key?("intake_order")
  end

  def test_recovery_auto_confirms_bytes_that_actually_landed
    logdev = device(writer: "ep-old")
    inode = logdev.dev.stat.ino
    id = logdev.receipts.register_pending(
      path: @logfile, inode: inode, offset: 0,
      bytes: "landed but no receipt\n".b, line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )
    File.binwrite(@logfile, "landed but no receipt\n")
    logdev.close

    report = store.recover!
    assert_include report.auto_confirmed, id
    assert_equal "confirmed", store.fold[id].state
  end

  def test_missing_inode_is_reported_not_overwritten
    logdev = device(writer: "ep-old")
    logdev.receipts.register_pending(
      path: @logfile, inode: 999_999_999, offset: 0,
      bytes: "vanished\n".b, line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )
    logdev.close

    report = store.recover!
    assert_equal 1, report.missing.size
    assert_equal "missing", store.fold[report.missing.first].state
  end

  def test_rotation_keeps_receipts_attributable_across_generations
    logdev = device(writer: "ep-old", shift_age: 1, shift_size: 10)
    logdev.write("a" * 20 + "\n")
    logdev.write("b" * 20 + "\n")
    logdev.close

    assert File.file?("#{@logfile}.0")
    ledger = store
    generations = ledger.fold.values.map(&:generation).uniq.sort
    assert_equal [1, 2], generations
    assert ledger.fold.values.all? { |r| r.state == "confirmed" }

    report = ledger.recover!
    assert_empty report.suspects
    assert_empty report.missing
  end

  def test_intake_order_and_line_write_counts
    logdev = device
    logdev.write("line zero chunk")
    logdev.write(" still line zero\nline one\n")
    logdev.close

    report = store.recover!
    ids = report.intake_order
    assert_equal ids, ids.sort
    assert_equal 2, report.line_write_counts[0]
    assert_equal 1, report.line_write_counts[1]
  end

  def test_filtered_entries_leave_no_enqueue_fact
    logger = Logger.new(
      @logfile, 0, 1048576,
      level: Logger::WARN,
      receipt_dir: @receipt_dir, writer_code: "ep-a", skip_header: true
    )
    logger.debug("filtered out")
    logger.info("also filtered")
    logger.warn("kept")
    logger.close

    records = store.fold.values
    assert_equal 1, records.size
    refute records.any? { |r| r.state == "queued" }
    assert File.binread(@logfile).include?("kept\n")
  end

  def test_unexported_report_explains_each_open_endpoint
    old_store = Logger::ReceiptStore.new(@receipt_dir, writer: "ep-old")
    FileUtils.touch(@logfile)
    inode = File.stat(@logfile).ino
    old_store.register_pending(
      path: @logfile, inode: inode, offset: 0, bytes: "x\n".b,
      line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )
    new_device = device(writer: "ep-new")
    new_device.write("waiting\n")
    new_device.close

    report = store.recover!
    assert report.unexported.key?("ep-old")
    assert report.unexported.key?("ep-new")
    assert_match(/not been acknowledged|not acknowledged/,
                 report.unexported["ep-old"].first["reason"])
    assert_match(/previous endpoint/,
                 report.unexported["ep-new"].first["reason"])
  end

  def test_compact_removes_only_confirmed_blobs
    logdev = device
    logdev.write("confirmed\n")
    logdev.receipts.register_pending(
      path: @logfile, inode: logdev.dev.stat.ino, offset: 99,
      bytes: "open\n".b, line_no: 1, line_seq: 0, write_no: 2,
      encoding: "UTF-8", valid_encoding: true
    )
    logdev.close

    ledger = store
    before = Dir.glob(File.join(@receipt_dir, "blobs", "*.bin")).size
    removed = ledger.compact!
    after = Dir.glob(File.join(@receipt_dir, "blobs", "*.bin")).size
    assert_equal 1, removed
    assert_equal before - 1, after
    assert File.file?(@logfile)
  end

  def test_torn_ledger_tail_does_not_hide_proven_prefix
    logdev = device
    logdev.write("durable line\n")
    logdev.close
    File.open(File.join(@receipt_dir, "ledger.jsonl"), "ab") do |ledger|
      ledger.write('{"event":"write","id":"torn",')
    end

    records = store.fold
    assert records.values.any? { |r| r.state == "confirmed" }
    assert_nil records["torn"]
  end

  def test_torn_ledger_line_does_not_hide_later_records
    logdev = device
    logdev.write("before\n")
    logdev.close
    ledger_file = File.join(@receipt_dir, "ledger.jsonl")
    File.binwrite(ledger_file, File.binread(ledger_file) + '{"broken":')

    resumed = device(writer: "ep-b")
    resumed.write("after\n")
    resumed.close

    records = store.fold
    assert_include File.binread(@logfile), "before\n"
    assert_include File.binread(@logfile), "after\n"
    assert records.values.any? { |r| r.id.start_with?("ep-b") && r.state == "confirmed" }
    assert_nil records["broken"]
  end

  def test_queued_fragments_flush_in_intake_order_after_unblock
    ledger = Logger::ReceiptStore.new(@receipt_dir, writer: "ep-old")
    FileUtils.touch(@logfile)
    inode = File.stat(@logfile).ino
    old_id = ledger.register_pending(
      path: @logfile, inode: inode, offset: 0,
      bytes: "old\n".b, line_no: 0, line_seq: 0, write_no: 1,
      encoding: "UTF-8", valid_encoding: true
    )

    new_device = device(writer: "ep-new")
    new_device.write("alpha\n")
    new_device.write("beta\n")
    assert_equal 2, new_device.receipts.queued_records.size

    File.binwrite(@logfile, "old\n")
    new_device.receipts.confirm(old_id, fsync_offset: 4)
    new_device.write("gamma\n")

    assert_equal "old\nalpha\nbeta\ngamma\n", File.binread(@logfile)
    assert_empty new_device.receipts.queued_records
    new_device.close
  end

  def test_concurrent_processes_keep_every_byte_attributed_and_whole
    lib_dir = File.expand_path("../../lib", __dir__)
    code = <<~RUBY
      $LOAD_PATH.unshift(#{lib_dir.dump})
      require "logger"
      writer, logfile, receipt_dir, count = ARGV
      logdev = Logger::LogDevice.new(
        logfile, receipt_dir: receipt_dir, writer_code: writer, skip_header: true
      )
      count.to_i.times { |i| logdev.write("\#{writer}-line-\#{i}\\n") }
      logdev.close
    RUBY

    processes = 3
    per_process = 25
    io = Array.new(processes) do |i|
      IO.popen([EnvUtil.rubybin, "--disable=gems", "-e", code,
                "ep#{i}", @logfile, @receipt_dir, per_process.to_s], err: [:child, :out])
    end
    output = io.map { |f| f.read }.join
    io.each { |f| Process.wait(f.pid) }
    assert_empty output

    lines = File.binread(@logfile).lines
    assert_equal processes * per_process, lines.size
    expected = Array.new(processes) { |i| (0...per_process).map { |j| "ep#{i}-line-#{j}\n" } }.flatten
    assert_equal expected.sort, lines.sort

    report = store.recover!
    assert_empty report.suspects
    assert_empty report.missing
    assert_equal processes, report.new_bytes_per_writer.size
    processes.times do |i|
      expected_bytes = (0...per_process).sum { |j| "ep#{i}-line-#{j}\n".bytesize }
      assert_equal expected_bytes, report.new_bytes_per_writer["ep#{i}"]
    end
  end
end
