# frozen_string_literal: true

require "digest"
require "securerandom"
require "zlib"

require_relative "errors"
require_relative "storage"
require_relative "sparse_object_storage"
require_relative "source"
require_relative "ledger"
require_relative "entry_evidence"
require_relative "inspector"
require_relative "recipient"

module ZipKit
  module Resumable
    # The export job orchestrator. It is safe to construct a fresh instance in a
    # new process over the same durable storage and a reloaded {JobLedger};
    # {#run!} (and its alias {#resume!}) reconcile every held request and every
    # uncommitted item before writing anything new.
    #
    # Invariants enforced here:
    #
    # * Existing archive prefix bytes are never rewritten or truncated - every
    #   mutation is a conditional append at the storage-reported end.
    # * Committed entries and a committed central directory are never written
    #   twice.
    # * An uncommitted entry is adopted only when {EvidenceGate} proves it;
    #   otherwise its bytes are recorded as an orphan range and the item is
    #   re-fetched from the source and appended anew.
    # * The central directory (headers + EOCD in one final append) is rebuilt
    #   deterministically and reconciled by its held request id.
    # * Job callbacks are fenced by run id / archive path.
    class ResumableExporter
      EFS_FLAG = 0x0800
      DATA_DESCRIPTOR_FLAG = 0x0008
      STORED = 0

      attr_reader :storage, :ledger, :manifest, :source_store, :writer, :cursor

      def initialize(storage:, ledger:, manifest:, source_store: nil, writer: ZipKit::ZipWriter.new)
        unless storage.respond_to?(:append) && storage.respond_to?(:query_request) && storage.respond_to?(:read_at)
          raise ArgumentError, "storage must implement append, query_request and read_at"
        end
        @storage = storage
        @ledger = ledger
        @manifest = manifest
        @source_store = source_store
        @writer = writer
        # The writer-side cursor starts from the actual object end reported by
        # the storage, not from a byte counter kept in the previous process.
        @cursor = storage.size
      end

      # Execute the export, recovering any state left by earlier runs.
      # @return [DeliveryGate] the recipient gate for the completed job
      def run!
        ledger.record_event!("run_started", cursor: @cursor)
        ledger.save!

        manifest.items.each { |item| process_item!(item) }

        finalize_directory!
        publish!
        DeliveryGate.new(ledger)
      rescue ReceiptLost => error
        ledger.record_event!("run_stopped_after_lost_receipt",
          request_id: error.request_id, landed_offset: error.landed_offset)
        ledger.save!
        raise
      end

      alias_method :resume!, :run!

      # Process one manifest item: adopt proven bytes, skip committed work, or
      # fetch and write a fresh entry. A source fetch failure aborts only this
      # item's attempt (its partial bytes become an orphan range) and the run
      # continues with the next item; a lost append receipt stops the run so a
      # reopening job can reconcile the held request.
      def process_item!(item)
        return :committed if ledger.committed?(item.key)

        assessment = assess_existing_attempt(item)
        if assessment&.complete?
          adopt_recovered_entry!(item, assessment)
          return :recovered
        end

        if assessment
          attempt = ledger.latest_attempt(item.key)
          ledger.record_orphan_range!(
            item.key,
            assessment.candidate_range || { start: @cursor, end: @cursor },
            reason: "incomplete_or_unverifiable_attempt",
            attempt_id: attempt&.dig("attempt_id"),
            missing_evidence: assessment.missing_evidence
          )
          if attempt && attempt["status"] != "aborted_halfwrite"
            ledger.mark_attempt_status!(item.key, attempt["attempt_id"], "rejected_for_rewrite",
              missing_evidence: assessment.missing_evidence)
          end
        end

        write_entry_from_source!(item)
        :written
      rescue SourceFetchError => error
        attempt = ledger.latest_attempt(item.key)
        orphan_range = orphan_range_for(attempt)
        ledger.mark_attempt_aborted!(item.key, attempt&.dig("attempt_id"),
          reason: error.class.name, message: error.message, orphan_range: orphan_range)
        if orphan_range
          ledger.record_orphan_range!(item.key, orphan_range,
            reason: "source_fetch_interrupted", attempt_id: attempt&.dig("attempt_id"),
            missing_evidence: ["source_fetch_failed: #{error.message}"])
        end
        ledger.record_event!("item_attempt_aborted", item: item.key, reason: error.message)
        ledger.save!
        :aborted
      end

      # Deliver a job-level callback (for example a late failure report from a
      # superseded worker). Callbacks are fenced by archive path and run epoch.
      #
      # @return [Symbol] `:applied`, `:ignored_stale_run` or `:ignored_wrong_path`
      def deliver_callback!(run_id:, archive_path:, status:, reason: nil)
        callback = {
          "received_at" => ledger.utc_now,
          "run_id" => run_id,
          "archive_path" => archive_path,
          "status" => status,
          "reason" => reason
        }
        if archive_path != ledger.archive_path
          ledger.record_stale_callback!(callback.merge("disposition" => "ignored_wrong_path",
            "current_archive_path" => ledger.archive_path))
          return :ignored_wrong_path
        end
        if run_id != ledger.run_id
          ledger.record_stale_callback!(callback.merge("disposition" => "ignored_stale_run",
            "current_run_id" => ledger.run_id))
          return :ignored_stale_run
        end

        ledger.record_event!("callback_applied", callback)
        ledger.save!
        :applied
      end

      private

      def assess_existing_attempt(item)
        attempt = ledger.latest_attempt(item.key)
        return nil unless attempt && Array(attempt["requests"]).any?

        EvidenceGate.new.assess(storage: storage, item: item, attempt: attempt)
      end

      def adopt_recovered_entry!(item, assessment)
        ledger.commit_item!(item.key, entry: assessment.entry, evidence: assessment.evidence, recovered: true)
        # The storage end already includes the adopted bytes (and possibly
        # later appends from this resumed run); never move the cursor backwards.
        @cursor = [@cursor, assessment.entry[:entry_end]].max
        ledger.record_event!("item_recovered_from_existing_bytes",
          item: item.key, offset: assessment.entry[:local_header_offset],
          evidence: assessment.evidence)
        ledger.save!
      end

      def write_entry_from_source!(item)
        raise SourceFetchError, "No source store configured for #{item.key}" unless source_store

        attempt_number = ledger.next_attempt_number(item.key)
        attempt_id = "#{ledger.job_id}:#{ledger.run_id}:#{item.key}:attempt-#{attempt_number}"
        ledger.create_attempt!(item.key, attempt_id, status: "writing")

        flags = DATA_DESCRIPTOR_FLAG
        flags |= EFS_FLAG unless item.archive_name.ascii_only?
        mtime = item.mtime

        header_blob = "".b
        writer.write_local_file_header(
          io: header_blob,
          filename: item.archive_name,
          compressed_size: 0,
          uncompressed_size: 0,
          crc32: 0,
          gp_flags: flags,
          mtime: mtime,
          storage_mode: STORED,
          extended_timestamp: true
        )

        header_receipt = append_segment!(
          item_key: item.key, attempt_id: attempt_id,
          purpose: "local_header", bytes: header_blob, seq: 0
        )
        header_offset = header_receipt.offset

        crc = ZipKit::StreamCRC32.new
        digest = Digest::SHA256.new
        payload_size = 0
        sequence = 1

        source_store.open(item).each do |chunk|
          chunk = chunk.b
          next if chunk.empty?
          crc << chunk
          digest << chunk
          payload_size += chunk.bytesize
          append_segment!(
            item_key: item.key, attempt_id: attempt_id,
            purpose: "payload", bytes: chunk, seq: sequence
          )
          sequence += 1
        end

        unless digest.hexdigest == item.digest
          raise SourceFetchError,
                "Fetched bytes for #{item.key} do not match the manifest digest " \
                "(expected #{item.digest}, got #{digest.hexdigest})"
        end

        descriptor_blob = "".b
        writer.write_data_descriptor(
          io: descriptor_blob,
          compressed_size: payload_size,
          uncompressed_size: payload_size,
          crc32: crc.to_i
        )
        descriptor_receipt = append_segment!(
          item_key: item.key, attempt_id: attempt_id,
          purpose: "data_descriptor", bytes: descriptor_blob, seq: 0
        )

        entry = {
          archive_name: item.archive_name,
          local_header_offset: header_offset,
          header_size: header_blob.bytesize,
          crc32: crc.to_i,
          compressed_size: payload_size,
          uncompressed_size: payload_size,
          storage_mode: STORED,
          gp_flags: flags,
          mtime_epoch: item.mtime_epoch,
          data_descriptor_offset: descriptor_receipt.offset,
          data_descriptor_size: descriptor_blob.bytesize,
          entry_end: descriptor_receipt.end_offset,
          payload_size: payload_size,
          payload_sha256: digest.hexdigest
        }
        evidence = [
          "streaming_crc32=#{crc.to_i}",
          "streaming_sha256=#{digest.hexdigest}",
          "manifest_version=#{item.version}",
          "append_requests=#{sequence + 1}"
        ]
        ledger.commit_item!(item.key, entry: entry, evidence: evidence, recovered: false)
        ledger.record_event!("item_written", item: item.key, offset: header_offset, size: payload_size)
        ledger.save!
        entry
      end

      # WAL-record one append intent, issue the conditional append, and record
      # the confirmation. If the storage drops the receipt after landing, the
      # intent stays `held` in the ledger and {ReceiptLost} propagates.
      def append_segment!(item_key:, attempt_id:, purpose:, bytes:, seq:)
        request_id = "#{attempt_id}:#{purpose}:#{seq}"
        sha256 = Digest::SHA256.hexdigest(bytes)
        ledger.record_append_intent!(item_key, attempt_id, {
          "request_id" => request_id,
          "purpose" => purpose,
          "seq" => seq,
          "expected_end" => @cursor,
          "bytesize" => bytes.bytesize,
          "sha256" => sha256,
          "ledger_status" => "held"
        })

        receipt = storage.append(
          request_id: request_id,
          expected_end: @cursor,
          bytes: bytes,
          purpose: purpose,
          job_id: ledger.job_id,
          run_id: ledger.run_id,
          item_key: item_key
        )

        @cursor = receipt.end_offset
        ledger.mark_request_confirmed!(item_key, attempt_id, request_id, offset: receipt.offset)
        receipt
      end

      def orphan_range_for(attempt)
        return nil unless attempt && Array(attempt["requests"]).any?
        header_request = attempt["requests"].find { |request| request["purpose"] == "local_header" }
        return nil unless header_request
        header_record = storage.query_request(header_request["request_id"])
        return nil unless header_record&.landed?
        { start: header_record.offset, end: @cursor }
      end

      def finalize_directory!
        directory = ledger.directory_state

        if directory["state"] == "committed"
          return directory
        end

        entries = manifest.items.map { |item| ledger.committed_entry(item.key) }
        uncommitted = manifest.items.reject { |item| ledger.committed?(item.key) }.map(&:key)
        raise Error, "Cannot write central directory; uncommitted items: #{uncommitted.join(", ")}" unless uncommitted.empty?

        if directory["state"] == "append_held" && directory["request_id"]
          recovered = reconcile_held_directory!(directory, entries)
          return recovered if recovered
        end

        cdir_offset = @cursor
        blob, cdir_size = build_directory_blob(cdir_offset, entries)
        request_id = "#{ledger.job_id}:central_directory:v1"
        sha256 = Digest::SHA256.hexdigest(blob)

        ledger.set_directory_plan!(
          request_id: request_id, offset: cdir_offset, size: blob.bytesize, sha256: sha256
        )

        receipt = storage.append(
          request_id: request_id,
          expected_end: cdir_offset,
          bytes: blob,
          purpose: "central_directory",
          job_id: ledger.job_id,
          run_id: ledger.run_id
        )
        @cursor = receipt.end_offset

        ledger.commit_directory!(
          request_id: request_id,
          offset: receipt.offset,
          size: receipt.bytesize,
          sha256: receipt.sha256,
          cdir_size: cdir_size,
          recovered_from_lost_receipt: false
        )
        ledger.record_event!("central_directory_committed", offset: receipt.offset, size: receipt.bytesize)
        ledger.save!
        ledger.directory_state
      end

      # Reconcile a central-directory append whose receipt was lost. The request
      # must be landed at the planned offset and its stored bytes must reproduce
      # the deterministically rebuilt directory exactly. Returns the committed
      # directory hash, or nil when the request has not landed yet.
      def reconcile_held_directory!(directory, entries)
        request = storage.query_request(directory["request_id"])
        return nil unless request&.landed?

        cdir_offset = directory["offset"]
        blob, cdir_size = build_directory_blob(cdir_offset, entries)
        stored = storage.read_at(request.offset, request.bytesize)
        rebuilt_sha = Digest::SHA256.hexdigest(blob)

        unless request.offset == cdir_offset &&
               request.bytesize == blob.bytesize &&
               stored && Digest::SHA256.hexdigest(stored) == rebuilt_sha
          raise Error,
                "Held central directory request #{directory["request_id"]} landed at " \
                "#{request.offset}/#{request.bytesize} but does not match the rebuilt directory " \
                "at #{cdir_offset}/#{blob.bytesize}"
        end

        @cursor = request.end_offset
        ledger.commit_directory!(
          request_id: request.request_id,
          offset: request.offset,
          size: request.bytesize,
          sha256: rebuilt_sha,
          cdir_size: cdir_size,
          recovered_from_lost_receipt: true
        )
        ledger.record_event!("central_directory_recovered_from_held_request",
          request_id: request.request_id, offset: request.offset)
        ledger.save!
        ledger.directory_state
      end

      def build_directory_blob(cdir_offset, entries)
        headers = "".b
        entries.each do |entry|
          writer.write_central_directory_file_header(
            io: headers,
            local_file_header_location: entry["local_header_offset"],
            gp_flags: entry["gp_flags"],
            storage_mode: entry["storage_mode"],
            compressed_size: entry["compressed_size"],
            uncompressed_size: entry["uncompressed_size"],
            mtime: Time.at(entry["mtime_epoch"]).utc,
            crc32: entry["crc32"],
            filename: entry["archive_name"],
            unix_permissions: 0o644,
            extended_timestamp: true
          )
        end

        cdir_size = headers.bytesize
        eocd = "".b
        writer.write_end_of_central_directory(
          io: eocd,
          start_of_central_directory_location: cdir_offset,
          central_directory_size: cdir_size,
          num_files_in_archive: entries.length
        )
        [headers << eocd, cdir_size]
      end

      def publish!
        archive_size = storage.size
        ledger.mark_completed!(archive_size: archive_size)
        ledger.record_event!("export_completed", archive_size: archive_size)
        ledger.save!
      end
    end
  end
end
