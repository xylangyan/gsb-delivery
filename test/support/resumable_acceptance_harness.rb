# frozen_string_literal: true

# Shared three-item scenario harness for the GSB1109-PERSONAL-43925 resumable
# ZIP export task. It drives the exact narrative from the task statement:
#
#   phase 1 (old job run-0001):
#     * alpha is written completely and accounted for;
#     * beta's first fetch writes its local header and one payload chunk, then
#       the source breaks off (half-written bytes stay in the object);
#     * gamma's body and data descriptor are fully appended, but the descriptor
#       success receipt is dropped before the item is committed to the ledger;
#   phase 2 (new job run-0002):
#     * gamma is recovered from its held requests + verified bytes (no rewrite);
#     * beta is re-fetched and written again at the current end;
#     * the central directory append lands but its receipt is dropped;
#   phase 3 (reopen run-0003):
#     * the held directory request is queried and reconciled - no new append;
#   callback:
#     * the old job's late failure for the same archive path is fenced out.
#
# The same harness runs against {ZipKit::Resumable::MemoryObjectStorage} (a
# normal contiguous object) and {ZipKit::Resumable::SparseOffsetStorage} (a
# storage double that places gamma's local header beyond 0xFFFFFFFF).

require "fileutils"

require_relative "../../lib/zip_kit/resumable"
require "zip"

module ZipKit
  module Resumable
    module Acceptance
      JOB_ID = "GSB1109-PERSONAL-43925"
      ARCHIVE_PATH = "partners/GSB1109-PERSONAL-43925/partner-originals.zip"
      OLD_RUN = "old-export-run-0001"
      NEW_RUN_2 = "new-export-run-0002"
      NEW_RUN_3 = "new-export-run-0003"
      SAMPLE_MTIME = Time.utc(2026, 12, 3, 8, 0, 0)
      HIGH_OFFSET_BASE = 0x1_0000_0000

      def self.sample_items
        [
          SourceItem.new(
            key: "alpha",
            archive_name: "originals/alpha-delivery-note.txt",
            version: "partner-alpha/object@2026.11.03-01",
            mtime: SAMPLE_MTIME,
            content: <<~TEXT
              Partner A - delivery note
              Job: GSB1109-PERSONAL-43925
              Item: 01 of 03
              This first item is complete in the very first export run.
            TEXT
          ),
          SourceItem.new(
            key: "beta",
            archive_name: "originals/beta-shipment-manifest.csv",
            version: "partner-beta/object@2026.11.03-02",
            mtime: SAMPLE_MTIME,
            content: <<~CSV
              sku,description,qty,weight_kg
              B-1001,copper-bracket,120,4.2
              B-1002,steel-hinge,640,11.8
              B-1003,rubber-gasket,2400,3.1
              B-1004,brass-connector,96,7.7
            CSV
          ),
          SourceItem.new(
            key: "gamma",
            archive_name: "originals/gamma-checksum-bundle.bin",
            version: "partner-gamma/object@2026.11.03-03",
            mtime: SAMPLE_MTIME,
            content: Array.new(137) { |index| ((index * 7 + 3) % 256) }.pack("C*") + "GAMMA-OK"
          )
        ]
      end

      def self.memory_storage
        MemoryObjectStorage.new(object_key: ARCHIVE_PATH)
      end

      # Storage double whose offset policy jumps the gamma local-header append to
      # a simulated backend extent above the 32-bit ZIP offset limit. Gamma's own
      # bytes are only ~145 bytes; the high position is purely an offset-space
      # simulation, kept sparse.
      def self.offset_storage(high_base: HIGH_OFFSET_BASE, jump_extra: 0x2000)
        policy = lambda do |request, expected_end, _bytes|
          if request.purpose == "local_header" && request.item_key == "gamma"
            high_base + jump_extra
          else
            expected_end
          end
        end
        SparseOffsetStorage.new(object_key: ARCHIVE_PATH, offset_policy: policy)
      end

      class Scenario
        attr_reader :workdir, :items, :manifest, :storage, :ledger_path,
                    :phase1_ledger, :phase2_ledger, :final_ledger,
                    :phase1_source, :phase2_source, :phase3_source,
                    :phase1_stop, :cd_stop, :callback_result,
                    :cd_landed_request, :cd_bytes_after_loss,
                    :size_after_cd_landed, :size_before_phase3,
                    :size_after_phase3, :request_count_before_phase3,
                    :request_count_after_phase3, :inspection,
                    :zip_names, :zip_contents, :zip_offsets, :zip_path

        def initialize(workdir:, storage:, items: Acceptance.sample_items,
                       lose_cd_receipt: true, source_chunk_size: 24)
          @workdir = workdir
          FileUtils.mkdir_p(workdir)
          @items = items
          @manifest = SourceManifest.new(items)
          @storage = storage
          @lose_cd_receipt = lose_cd_receipt
          @source_chunk_size = source_chunk_size
          @ledger_path = File.join(workdir, "job-ledger.json")
          @phase1_fingerprints = {}
        end

        def expected_names
          items.map(&:archive_name)
        end

        # Phase 1: the old job writes alpha, half-writes beta and fully writes
        # gamma before its gamma-descriptor receipt is lost.
        def run_old_job!
          ledger = JobLedger.new(path: ledger_path, job_id: JOB_ID,
                                 archive_path: ARCHIVE_PATH, run_id: OLD_RUN)
          @phase1_source = PartnerSourceStore.new(
            manifest,
            fault_plan: { "beta" => { interrupt_after_chunks: 1 } },
            chunk_size: @source_chunk_size
          )
          storage.lose_receipts_matching!(/gamma:attempt-1:data_descriptor/)
          exporter = ResumableExporter.new(
            storage: storage, ledger: ledger, manifest: manifest, source_store: @phase1_source
          )
          begin
            exporter.run!
            @phase1_completed = true
          rescue ReceiptLost => error
            @phase1_stop = error
          end
          @phase1_ledger = ledger
          @phase1_exporter = exporter
          capture_fingerprints!
          self
        end

        # Phase 2: a new job reopens the ledger, recovers gamma, rewrites beta
        # and writes the central directory - whose final append receipt is lost.
        def run_new_job_until_directory_loss!
          ledger = JobLedger.open(ledger_path, run_id: NEW_RUN_2)
          @phase2_source = PartnerSourceStore.new(manifest, chunk_size: @source_chunk_size)
          storage.lose_receipts_matching!(/central_directory/) if @lose_cd_receipt
          @phase2_exporter = ResumableExporter.new(
            storage: storage, ledger: ledger, manifest: manifest, source_store: @phase2_source
          )
          begin
            @phase2_exporter.resume!
            @phase2_completed = true
          rescue ReceiptLost => error
            @cd_stop = error
          end
          @phase2_ledger = ledger

          directory = ledger.directory_state
          if directory["state"] == "append_held" && directory["request_id"]
            request = storage.query_request(directory["request_id"])
            @cd_landed_request = request
            @cd_bytes_after_loss = storage.read_at(request.offset, request.bytesize) if request&.landed?
            @size_after_cd_landed = storage.size
          elsif directory["state"] == "committed"
            @cd_bytes_after_loss = nil
            @size_after_cd_landed = storage.size
          end
          capture_fingerprints!
          self
        end

        # Phase 3: another reopen reconciles the held directory append without
        # writing anything.
        def reopen_and_finalize!
          @size_before_phase3 = storage.size
          @request_count_before_phase3 = storage.requests.size
          ledger = JobLedger.open(ledger_path, run_id: NEW_RUN_3)
          @phase3_source = PartnerSourceStore.new(manifest, chunk_size: @source_chunk_size)
          @final_exporter = ResumableExporter.new(
            storage: storage, ledger: ledger, manifest: manifest, source_store: @phase3_source
          )
          @final_exporter.resume!
          @final_ledger = ledger
          @size_after_phase3 = storage.size
          @request_count_after_phase3 = storage.requests.size
          capture_fingerprints!
          self
        end

        # The old job's late failure for the same archive path arrives after the
        # new job has completed everything.
        def deliver_old_job_failure!
          @callback_result = @final_exporter.deliver_callback!(
            run_id: OLD_RUN,
            archive_path: ARCHIVE_PATH,
            status: "failed",
            reason: "old export worker reported failure after its process exited"
          )
          self
        end

        # Read the finished archive with rubyzip through the central directory
        # (materializing the sparse double to a sparse file first) and with the
        # built-in inspector.
        def verify_with_rubyzip!(file_name = "partner-bundle.zip")
          @zip_path = File.join(workdir, file_name)
          if storage.respond_to?(:materialize_to)
            storage.materialize_to(@zip_path)
          else
            File.binwrite(@zip_path, storage.archive_bytes)
          end

          Zip::File.open(@zip_path) do |zip_file|
            @zip_names = zip_file.entries.map(&:name)
            @zip_contents = {}
            @zip_offsets = {}
            zip_file.entries.each do |entry|
              @zip_contents[entry.name] = zip_file.read(entry.name)
              @zip_offsets[entry.name] = entry.local_header_offset
            end
          end

          @inspection = ArchiveInspector.read(storage)
          self
        end

        # Convenience driver used by the sample script.
        def run_all!(zip_file_name: "partner-bundle.zip")
          run_old_job!
          run_new_job_until_directory_loss!
          reopen_and_finalize!
          deliver_old_job_failure!
          verify_with_rubyzip!(zip_file_name)
          self
        end

        def fingerprints
          @phase1_fingerprints
        end

        # Re-read every request range and confirm its bytes/hash are unchanged
        # after all job switches (the confirmed prefix is never rewritten).
        def assert_prefixes_unchanged!
          storage.requests.each_value do |request|
            next unless request.landed?
            bytes = storage.read_at(request.offset, request.bytesize)
            unless bytes && Digest::SHA256.hexdigest(bytes) == request.sha256
              raise "Stored range for #{request.request_id} changed after reopen"
            end
          end
        end

        private

        def capture_fingerprints!
          storage.requests.each_value do |request|
            next unless request.landed?
            @phase1_fingerprints[request.request_id] = {
              offset: request.offset,
              end_offset: request.end_offset,
              bytesize: request.bytesize,
              sha256: request.sha256
            }
          end
        end
      end
    end
  end
end
