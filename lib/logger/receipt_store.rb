# frozen_string_literal: true

require 'json'
require 'time'
require 'securerandom'
require 'monitor'
require 'fileutils'

class Logger
  # Stable code identifying one receiving endpoint (one LogDevice instance).
  module WriterIdentity
    def self.generate
      "w#{Process.pid}-#{SecureRandom.hex(4)}"
    end
  end

  # ReceiptStore is a durable intake ledger for a Logger::LogDevice.
  #
  # Every accepted fragment of a log line is registered *before* it is
  # written, and acknowledged only after the bytes are on disk.  The ledger
  # is an append-only JSONL file protected with flock(2), so several
  # receiving endpoints (processes or threads) may share one directory.
  #
  # The store never modifies log files.  Recovery only appends events to the
  # ledger and writes human/machine readable reports; bytes that cannot be
  # proven are left untouched instead of being overwritten.
  class ReceiptStore
    include MonitorMixin

    LEDGER_NAME = "ledger.jsonl"
    BLOB_DIR = "blobs"
    REPORT_DIR = "reports"
    LOCK_NAME = "ledger.lock"

    # One folded view of a single registered write.
    Record = Struct.new(
      :id, :writer, :path, :inode, :generation, :offset, :actual_offset,
      :bytesize, :blob, :line_no, :line_seq, :write_no, :encoding,
      :valid_encoding, :partial_multibyte, :state, :created_at,
      :confirmed_at, :error_position, :error_message, :seq,
      keyword_init: true
    ) do
      def initialize(**)
        super
        self.state ||= "pending"
        self.valid_encoding = true if valid_encoding.nil?
        self.partial_multibyte = false if partial_multibyte.nil?
      end
    end

    # Result of a recovery pass over the ledger.
    RecoveryReport = Struct.new(
      :at, :receipts, :new_bytes_per_writer, :line_write_counts,
      :earliest_error_position, :intake_order, :suspects, :missing,
      :unexported, :auto_confirmed,
      keyword_init: true
    )

    attr_reader :dir, :writer, :ledger_path

    def initialize(dir, writer: WriterIdentity.generate)
      mon_initialize
      @dir = File.expand_path(dir)
      @writer = writer
      @blob_dir = File.join(@dir, BLOB_DIR)
      @report_dir = File.join(@dir, REPORT_DIR)
      @ledger_path = File.join(@dir, LEDGER_NAME)
      @lock_path = File.join(@dir, LOCK_NAME)
      @write_seq = 0
      @generation = 0
      @records = {}
      @fold_offset = 0
      @next_seq = 0
      FileUtils.mkdir_p(@dir)
      FileUtils.mkdir_p(@blob_dir)
      FileUtils.mkdir_p(@report_dir)
      FileUtils.touch(@ledger_path)
      rebuild_counters
      reload_fold
    end

    # Bump the open generation; called whenever the endpoint (re)opens a
    # file, including after a rotation.
    def opened(path, inode:)
      @generation += 1
      append_event(
        "event" => "open",
        "writer" => @writer,
        "path" => path,
        "inode" => inode,
        "generation" => @generation,
        "at" => stamp
      )
      @generation
    end

    def generation
      synchronize { @generation }
    end

    # Annotate that +path+ (inode +inode+) was moved to +shifted+ during a
    # rotation performed by this endpoint.
    def rotated(path:, inode:, shifted:, generation:)
      append_event(
        "event" => "rotate",
        "writer" => @writer,
        "path" => path,
        "inode" => inode,
        "shifted" => shifted,
        "generation" => generation,
        "at" => stamp
      )
    end

    # Register a fragment before it reaches the log file.  The exact bytes
    # are copied into a blob so the format captured at intake time can be
    # checked later even if the log file itself is in doubt.
    #
    # state "pending" means the bytes are being written now; state "queued"
    # means this endpoint is holding them because another endpoint still
    # has unacknowledged bytes on the same path.
    def register_pending(path:, inode:, offset:, bytes:, line_no:, line_seq:,
                         write_no:, encoding:, valid_encoding:,
                         partial_multibyte: false, state: "pending")
      id = next_id
      blob_name = "#{id}.bin"
      blob_path = File.join(@blob_dir, blob_name)
      File.binwrite(blob_path, bytes)
      append_event(
        "event" => state == "queued" ? "enqueue" : "write",
        "id" => id,
        "writer" => @writer,
        "path" => path,
        "inode" => inode,
        "generation" => @generation,
        "offset" => offset,
        "bytesize" => bytes.bytesize,
        "blob" => blob_name,
        "line_no" => line_no,
        "line_seq" => line_seq,
        "write_no" => write_no,
        "encoding" => encoding,
        "valid_encoding" => valid_encoding,
        "partial_multibyte" => partial_multibyte,
        "state" => state,
        "at" => stamp
      )
      id
    end

    # Move a queued fragment onto the real log file once the path is clear.
    def dispatch(id, path:, inode:, offset:, generation:)
      append_event(
        "event" => "dispatch",
        "id" => id,
        "writer" => @writer,
        "path" => path,
        "inode" => inode,
        "offset" => offset,
        "generation" => generation,
        "state" => "pending",
        "at" => stamp
      )
    end

    # Acknowledge a registered write after its bytes have been flushed.
    def confirm(id, fsync_offset:)
      append_event(
        "event" => "confirm",
        "id" => id,
        "writer" => @writer,
        "fsync_offset" => fsync_offset,
        "at" => stamp
      )
    end

    # Record a failure that happened between the real write and its
    # acknowledgement.  +position+ is the byte offset, relative to the
    # registered region, at which the file actually stops.
    def error!(id, position:, message:)
      append_event(
        "event" => "error",
        "id" => id,
        "writer" => @writer,
        "position" => position,
        "message" => message,
        "at" => stamp
      )
    end

    # Persist a recovery verdict so a later restart folds to the same state.
    def mark_state(id, state, reason: nil)
      append_event(
        "event" => "state",
        "id" => id,
        "writer" => @writer,
        "state" => state,
        "reason" => reason,
        "at" => stamp
      )
    end

    def pending_byte_count(writer: @writer)
      current_records.values
                     .select { |r| r.writer == writer && r.state == "pending" }
                     .sum(&:bytesize)
    end

    def pending?(writer: @writer)
      current_records.values.any? { |r| r.writer == writer && r.state == "pending" }
    end

    # Snapshot of foreign, still-pending receipt ids that already existed on
    # +path+ when this endpoint opened it.  These are bytes inherited from a
    # possibly defunct prior endpoint, so this endpoint holds back until they
    # are resolved.  Pending records that appear later, while both endpoints
    # are alive, are ordinary transient traffic and never block.
    # Snapshot of foreign, still-pending receipt ids that already existed on
    # the physical file +inode+ when this endpoint opened it.  These are
    # bytes inherited from a possibly defunct prior endpoint, so this
    # endpoint holds back until they are resolved.  Pending records created
    # later, or records attached to an older (rotated away) inode, never
    # block.
    def inherited_pending_ids(path, inode: nil)
      current_records.values
                     .select do |r|
                       r.path == path && r.writer != @writer && r.state == "pending" &&
                         (inode.nil? || r.inode == inode)
                     end
                     .map(&:id)
    end

    # Drop inherited ids that have since been acknowledged or otherwise
    # settled, without adding any new ones.
    def prune_pending(ids)
      ids.select { |id| (record = current_records[id]) && record.state == "pending" }
    end

    # True when writing to +path+ now could overwrite bytes that are not yet
    # settled.  A +suspect+ tail is always unsafe; an inherited +pending+
    # receipt blocks until the prior endpoint acknowledges or is recovered.
    def path_blocked?(path, inherited_ids = [])
      inherited = inherited_ids.dup
      current_records.values.any? do |r|
        next false unless r.path == path && r.writer != @writer
        next true if r.state == "suspect"
        r.state == "pending" && inherited.include?(r.id)
      end
    end

    def queued_records(writer: @writer)
      current_records.values
                     .select { |r| r.writer == writer && r.state == "queued" }
                     .sort_by(&:id)
    end

    # Fold the append-only ledger into current receipt records.
    def fold
      synchronize { reload_fold; @records.dup }
    end

    # Verify every receipt against the bytes actually on disk.
    #
    # Pending receipts whose region is provably present are acknowledged
    # (an auto-confirm event is appended).  Anything that cannot be proven
    # becomes "suspect" and is never overwritten.
    def recover!
      records = fold
      inode_index = build_inode_index(records)
      auto_confirmed = []

      records.each_value do |record|
        next unless record.state == "pending"
        status, actual_offset = verify(record, inode_index)
        case status
        when :verified
          record.actual_offset = actual_offset
          record.state = "confirmed"
          record.confirmed_at = stamp
          confirm(record.id, fsync_offset: actual_offset + record.bytesize)
          auto_confirmed << record.id
        when :missing
          record.state = "missing"
          mark_state(record.id, "missing",
                     reason: "file carrying inode #{record.inode} is no longer present")
        else
          record.state = "suspect"
          record.error_message ||=
            "registered bytes were not acknowledged and cannot be located on disk"
          mark_state(record.id, "suspect",
                     reason: "tail cannot be proven at byte #{record.error_position || "?"}: #{record.error_message}")
        end
      end

      suspects = records.values.select { |r| r.state == "suspect" }.map(&:id)
      missing = records.values.select { |r| r.state == "missing" }.map(&:id)
      report = build_report(records, suspects, missing, auto_confirmed)
      write_report(report)
      report
    end

    # Reassemble every fragment registered for one logical line, in intake
    # order.  Returns the raw bytes and whether they form valid characters.
    def join_line(line_no)
      parts = fold.values
                  .select { |r| r.line_no == line_no }
                  .sort_by { |r| [r.line_seq, r.seq || r.id] }
      return [+"".b, Encoding::BINARY.name, true] if parts.empty?
      encoding = parts.first.encoding || Encoding::BINARY.name
      bytes = +"".b
      parts.each { |r| bytes << read_bytes(r) }
      [bytes, encoding, bytes.force_encoding(encoding).valid_encoding?]
    end

    # Exact bytes registered for a receipt, taken from the intake blob.
    def read_bytes(record)
      blob_path = File.join(@blob_dir, record.blob) if record.blob
      if blob_path && File.file?(blob_path)
        File.binread(blob_path)
      else
        read_region(record) || +"".b
      end
    end

    # Remove blobs belonging to confirmed receipts.  Log files are never
    # touched.
    def compact!
      removed = 0
      fold.each_value do |record|
        next unless record.state == "confirmed" && record.blob
        blob_path = File.join(@blob_dir, record.blob)
        if File.file?(blob_path)
          File.unlink(blob_path)
          removed += 1
        end
      end
      removed
    end

    private

    def current_records
      synchronize { reload_fold; @records }
    end

    # Apply only ledger bytes appended since the last fold, so the common
    # path stays O(1) per write.  A trailing line without a newline is a
    # write still in progress and is revisited next time.
    def reload_fold
      size = File.size?(@ledger_path) || 0
      return if size <= @fold_offset
      File.open(@ledger_path, "rb") do |ledger|
        ledger.seek(@fold_offset)
        while (line = ledger.gets)
          unless line.end_with?("\n".b)
            break
          end
          begin
            apply_event(@records, JSON.parse(line), @next_seq)
            @next_seq += 1
          rescue JSON::ParserError
            # A sealed but unparseable (torn) line cannot name a receipt;
            # skip it without discarding the records around it.
          end
          @fold_offset = ledger.pos
        end
      end
    end

    def next_id
      synchronize do
        @write_seq += 1
        "#{@writer}-#{@write_seq}"
      end
    end

    def rebuild_counters
      max_seq = 0
      max_gen = 0
      each_event do |event|
        if %w[write enqueue].include?(event["event"]) && event["id"]&.start_with?("#{@writer}-")
          seq = event["id"].sub("#{@writer}-", "").to_i
          max_seq = seq if seq > max_seq
        end
        if event["event"] == "open" && event["writer"] == @writer
          max_gen = event["generation"].to_i if event["generation"].to_i > max_gen
        end
      end
      @write_seq = max_seq
      @generation = max_gen
    end

    def append_event(event)
      synchronize do
        File.open(@lock_path, File::RDWR | File::CREAT) do |lock|
          lock.flock(File::LOCK_EX)
          # Holding the inter-process lock, fold any events other endpoints
          # appended since our last view, so their confirmations cannot be
          # hidden by the event we are about to add.
          reload_fold
          line = JSON.generate(event) << "\n"
          # A crash in another process may have left a final line without
          # a newline; start this record on a fresh boundary.
          size = File.size?(@ledger_path) || 0
          if size > 0 && File.binread(@ledger_path, 1, size - 1) != "\n".b
            line = "\n".b << line
          end
          File.open(@ledger_path, "ab") do |ledger|
            ledger.write(line)
            ledger.flush
            ledger.fsync
          end
        end
        apply_event(@records, event, @next_seq)
        @next_seq += 1
        @fold_offset = File.size?(@ledger_path) || 0
      end
      event
    end

    def each_event
      return enum_for(__method__) unless block_given?
      each_event_with_index { |event, _index| yield event }
    end

    def each_event_with_index
      return enum_for(__method__) unless block_given?
      index = 0
      File.open(@ledger_path, "rb") do |ledger|
        ledger.each_line do |line|
          begin
            yield JSON.parse(line), index
            index += 1
          rescue JSON::ParserError
            # A torn line from a crash must not hide the proven records that
            # were appended before or after it.
            next
          end
        end
      end
    end

    def apply_event(records, event, index = nil)
      case event["event"]
      when "write", "enqueue"
        records[event["id"]] = Record.new(
          id: event["id"],
          writer: event["writer"],
          path: event["path"],
          inode: event["inode"],
          generation: event["generation"],
          offset: event["offset"],
          bytesize: event["bytesize"],
          blob: event["blob"],
          line_no: event["line_no"],
          line_seq: event["line_seq"],
          write_no: event["write_no"],
          encoding: event["encoding"],
          valid_encoding: event["valid_encoding"],
          partial_multibyte: event["partial_multibyte"],
          state: event["state"] || "pending",
          created_at: event["at"],
          seq: index
        )
      when "dispatch"
        if (record = records[event["id"]])
          record.path = event["path"]
          record.inode = event["inode"]
          record.offset = event["offset"]
          record.generation = event["generation"]
          record.state = "pending"
        end
      when "confirm"
        if (record = records[event["id"]])
          record.state = "confirmed"
          record.confirmed_at = event["at"]
        end
      when "state"
        if (record = records[event["id"]])
          record.state = event["state"]
          record.error_message = event["reason"] if event["reason"]
        end
      when "error"
        if (record = records[event["id"]])
          record.state = "suspect"
          position = event["position"]
          if position
            record.error_position = position if record.error_position.nil? || position < record.error_position
          end
          record.error_message = event["message"]
        end
      end
    end

    def build_inode_index(records)
      index = Hash.new { |h, k| h[k] = [] }
      records.each_value do |record|
        candidates = [record.path, *Dir.glob("#{record.path}.*")].uniq
        candidates.each do |candidate|
          next unless File.file?(candidate)
          stat = File.stat(candidate)
          # Only the physical file that actually carries the recorded
          # inode can hold the registered bytes.
          next unless stat.ino == record.inode
          index[record.inode] << [candidate, stat]
        end
      end
      index
    end

    def verify(record, inode_index)
      expected = read_bytes(record)
      inode_index[record.inode].each do |path, stat|
        next if stat.size < record.offset + record.bytesize
        content = read_region_at(path, record.offset, record.bytesize)
        return [:verified, record.offset] if content == expected
        located = locate_bytes(path, expected, record.offset)
        return [:verified, located] if located
      end
      if inode_index[record.inode].empty?
        [:missing, nil]
      else
        [:suspect, nil]
      end
    end

    def locate_bytes(path, needle, from_offset)
      File.open(path, "rb") do |file|
        file.seek(from_offset)
        head = file.read(needle.bytesize)
        return from_offset if head == needle
        file.seek(0)
        position = file.read.index(needle)
        return position if position
      end
      nil
    end

    def read_region(record)
      path = Dir.glob("#{record.path}*").find do |candidate|
        File.file?(candidate) && File.stat(candidate).ino == record.inode
      end
      return nil unless path
      read_region_at(path, record.actual_offset || record.offset, record.bytesize)
    end

    def read_region_at(path, offset, length)
      File.open(path, "rb") do |file|
        file.seek(offset)
        file.read(length)
      end
    rescue Errno::ENOENT
      nil
    end

    def build_report(records, suspects, missing, auto_confirmed)
      intake_order = records.values.sort_by { |r| r.seq || Float::INFINITY }.map(&:id)
      new_bytes = Hash.new(0)
      line_counts = Hash.new(0)
      records.each_value do |record|
        new_bytes[record.writer] += record.bytesize
        line_counts[record.line_no] += 1
      end
      earliest = records.values
                        .map(&:error_position)
                        .compact
                        .min
      unexported = {}
      records.values
             .select { |r| %w[queued pending suspect missing].include?(r.state) }
             .group_by(&:writer)
             .each do |writer, open_records|
        unexported[writer] = open_records.map do |r|
          {
            "id" => r.id,
            "path" => r.path,
            "state" => r.state,
            "bytesize" => r.bytesize,
            "reason" => unexported_reason(r)
          }
        end
      end
      RecoveryReport.new(
        at: stamp,
        receipts: records,
        new_bytes_per_writer: new_bytes,
        line_write_counts: line_counts,
        earliest_error_position: earliest,
        intake_order: intake_order,
        suspects: suspects,
        missing: missing,
        unexported: unexported,
        auto_confirmed: auto_confirmed
      )
    end

    def unexported_reason(record)
      case record.state
      when "queued"
        "held until the previous endpoint's unacknowledged bytes on this path are resolved"
      when "pending"
        "bytes written but not acknowledged before the endpoint changed"
      when "suspect"
        "tail cannot be proven; error at byte #{record.error_position || "?"}: #{record.error_message || "unknown error"}"
      when "missing"
        "file carrying inode #{record.inode} is no longer present"
      else
        record.state
      end
    end

    def write_report(report)
      payload = {
        "at" => report.at,
        "intake_order" => report.intake_order,
        "new_bytes_per_writer" => report.new_bytes_per_writer,
        "line_write_counts" => report.line_write_counts,
        "earliest_error_position" => report.earliest_error_position,
        "auto_confirmed" => report.auto_confirmed,
        "suspects" => report.suspects,
        "missing" => report.missing,
        "unexported" => report.unexported
      }
      name = "recovery-#{report.at.gsub(/[^0-9]/, "")}.json"
      File.binwrite(File.join(@report_dir, name), JSON.pretty_generate(payload) << "\n")
    end

    def stamp
      Time.now.utc.iso8601(6)
    end
  end
end
