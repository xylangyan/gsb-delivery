# frozen_string_literal: true

require "minitest/autorun"
require "fileutils"
require "tmpdir"
require "digest"
require "stringio"

$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__))
require_relative "../support/resumable_acceptance_harness"

A = ZipKit::Resumable::Acceptance

# Acceptance suite for the resumable three-item ZIP export. Run with the task
# bundle:
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby test/zip_kit/resumable_acceptance_test.rb
class ResumableAcceptanceTest < Minitest::Test
  def setup
    @workdir = Dir.mktmpdir("gsb-resumable-accept-")
  end

  def teardown
    FileUtils.rm_rf(@workdir)
  end

  # The full narrated scenario on a normal contiguous storage double:
  # three items, one complete, one half-written then re-fetched, one fully
  # written but unledgered and recovered by evidence, plus a lost directory
  # receipt and a stale late failure from the old job.
  def test_three_item_scenario_survives_job_switch_and_lost_receipts
    storage = A.memory_storage
    scenario = A::Scenario.new(workdir: @workdir, storage: storage)

    scenario.run_old_job!

    # ---- phase 1: the old job dies after losing gamma's descriptor receipt ----
    assert_kind_of ZipKit::Resumable::ReceiptLost, scenario.phase1_stop
    old_ledger = scenario.phase1_ledger

    assert old_ledger.committed?("alpha"), "alpha (item 1) is complete and accounted"
    refute old_ledger.committed?("beta"), "beta (item 2) only has a half write"
    refute old_ledger.committed?("gamma"), "gamma (item 3) was not recorded before the lost response"

    beta_attempt = old_ledger.item_state("beta")["attempts"].last
    assert_equal "aborted_halfwrite", beta_attempt["status"]
    assert_equal 2, beta_attempt["requests"].size, "beta wrote exactly a local header plus one payload chunk"
    beta_orphan = old_ledger.item_state("beta")["orphan_ranges"].last
    assert_equal "source_fetch_interrupted", beta_orphan["reason"]

    gamma_attempt = old_ledger.item_state("gamma")["attempts"].last
    assert_equal "writing", gamma_attempt["status"]
    gamma_attempt["requests"].each do |request|
      record = storage.query_request(request["request_id"])
      assert record&.landed?, "held request #{request["request_id"]} must be queryable as landed"
    end

    gamma_item = scenario.manifest["gamma"]
    phase1_assessment = ZipKit::Resumable::EvidenceGate.new.assess(
      storage: storage, item: gamma_item, attempt: gamma_attempt
    )
    assert phase1_assessment.complete?,
           "gamma's bytes are provably complete from held requests + evidence: " \
           "#{phase1_assessment.missing_evidence.inspect}"
    gamma_original_offset = phase1_assessment.entry[:local_header_offset]
    gamma_original_end = phase1_assessment.entry[:entry_end]

    phase1_size = storage.size
    phase1_prefix = storage.archive_bytes.dup

    # ---- phase 2: the new job recovers gamma and rewrites beta ----
    scenario.run_new_job_until_directory_loss!

    assert_kind_of ZipKit::Resumable::ReceiptLost, scenario.cd_stop
    new_ledger = scenario.phase2_ledger

    assert new_ledger.committed?("alpha")
    assert new_ledger.committed?("beta")
    assert new_ledger.committed?("gamma")

    gamma_recovery = new_ledger.item_state("gamma")["recovery"]
    assert_equal true, gamma_recovery["recovered_from_existing_bytes"]
    assert_equal gamma_original_offset,
                 new_ledger.committed_entry("gamma")["local_header_offset"],
                 "gamma must reuse the original bytes at the original offset (no double write)"
    assert_equal gamma_original_end, new_ledger.committed_entry("gamma")["entry_end"]

    beta_recovery = new_ledger.item_state("beta")["recovery"]
    assert_equal false, beta_recovery["recovered_from_existing_bytes"]
    beta_new_offset = new_ledger.committed_entry("beta")["local_header_offset"]
    assert_operator beta_new_offset, :>, beta_orphan["end"],
                    "the re-fetched beta is appended after the half-written bytes"

    # The new job never re-downloads gamma: recovery reads stored ranges only.
    assert_equal 0, scenario.phase2_source.fetch_attempts("gamma"),
                 "confirmed gamma prefix/bytes must not be re-fetched from the source"
    assert_equal 1, scenario.phase2_source.fetch_attempts("beta"),
                 "beta is fetched exactly once by the new job (the successful re-fetch)"
    assert_equal 1, scenario.phase1_source.fetch_attempts("beta"),
                 "the old job made one beta fetch that was interrupted after the first chunk"

    # The directory append landed even though its receipt was lost.
    directory_plan = new_ledger.directory_state
    assert_equal "append_held", directory_plan["state"]
    assert scenario.cd_landed_request.landed?
    cd_offset = scenario.cd_landed_request.offset
    cd_bytes_after_loss = scenario.cd_bytes_after_loss
    size_after_cd_landed = scenario.size_after_cd_landed
    request_count_at_cd_loss = storage.requests.size

    # Recipients only see "preparing" before the directory is committed.
    gate = ZipKit::Resumable::DeliveryGate.new(new_ledger)
    assert_equal "preparing", gate.state
    assert_raises(ZipKit::Resumable::NotReady) { gate.fetch_zip!(storage) }

    # ---- phase 3: reopen reconciles the held directory receipt ----
    scenario.reopen_and_finalize!
    final_ledger = scenario.final_ledger

    assert final_ledger.completed?
    assert_equal size_after_cd_landed, scenario.size_after_phase3,
                 "reopening after a lost directory receipt must not grow the archive"
    assert_equal request_count_at_cd_loss, scenario.request_count_after_phase3,
                 "reopening must not issue a second directory append"
    cd_bytes_after_reopen = storage.read_at(cd_offset, cd_bytes_after_loss.bytesize)
    assert_equal Digest::SHA256.hexdigest(cd_bytes_after_loss),
                 Digest::SHA256.hexdigest(cd_bytes_after_reopen),
                 "the central directory is the same bytes after reopen"

    ready_gate = ZipKit::Resumable::DeliveryGate.new(final_ledger)
    assert_equal "ready", ready_gate.state
    assert_equal storage.archive_bytes, ready_gate.fetch_zip!(storage)

    # ---- the old job's late failure for the same path is fenced out ----
    scenario.deliver_old_job_failure!
    assert_equal :ignored_stale_run, scenario.callback_result
    assert_equal 1, final_ledger.stale_callbacks.size
    assert final_ledger.committed?("alpha")
    assert final_ledger.committed?("beta")
    assert final_ledger.committed?("gamma")
    assert_equal size_after_cd_landed, storage.size,
                 "a stale late callback must not change the completed archive"

    # Physical fencing: an old-run conditional append with a stale expected end
    # is rejected by the storage.
    assert_raises(ZipKit::Resumable::StorageConflict) do
      storage.append(request_id: "old-run-wakeup-#{SecureRandom.hex(4)}",
                     expected_end: 0, bytes: "junk", purpose: "old_callback")
    end

    # ---- the archive is readable through the central directory ----
    scenario.verify_with_rubyzip!
    assert_equal scenario.expected_names, scenario.zip_names
    scenario.items.each do |item|
      assert_equal item.content, scenario.zip_contents[item.archive_name],
                   "content of #{item.key} must round-trip"
      committed = final_ledger.committed_entry(item.key)
      assert_equal committed["local_header_offset"], scenario.zip_offsets[item.archive_name],
                   "rubyzip CD offset for #{item.key} matches the ledger's actual position"

      info = scenario.inspection[:entries].find { |entry| entry.name == item.archive_name }
      refute_nil info
      assert_equal committed["local_header_offset"], info.local_header_offset
      assert_equal item.digest, Digest::SHA256.hexdigest(scenario.zip_contents[item.archive_name])
    end

    # The central directory never points at the half-written beta bytes.
    scenario.inspection[:entries].each do |entry|
      assert !(entry.local_header_offset >= beta_orphan["start"] &&
               entry.local_header_offset < beta_orphan["end"]),
             "directory entry #{entry.name} points into the half-written orphan range"
    end

    # The saved confirmed prefix is byte-identical after every reopen.
    scenario.assert_prefixes_unchanged!
    assert_equal phase1_prefix, storage.archive_bytes.byteslice(0, phase1_size),
                 "the original prefix must never be rewritten or truncated"
  end

  # Acceptance rerun with a storage double that simulates real (large) offsets:
  # gamma's short local header is placed beyond 0xFFFFFFFF, forcing ZIP64 in the
  # central directory and EOCD, and the archive must still read via the CD.
  def test_offset_simulating_storage_pushes_gamma_beyond_32bit_range
    storage = A.offset_storage
    scenario = A::Scenario.new(workdir: @workdir, storage: storage)
    scenario.run_all!

    final_ledger = scenario.final_ledger
    assert final_ledger.completed?
    assert_equal :ignored_stale_run, scenario.callback_result

    gamma_entry = final_ledger.committed_entry("gamma")
    assert_operator gamma_entry["local_header_offset"], :>, ZipKit::Resumable::EntryProbe::FOUR_BYTE_MAX_UINT
    assert_equal 0x1_0000_0000 + 0x2000, gamma_entry["local_header_offset"],
                 "the offset policy deterministically places gamma past 32-bit range"

    scenario.verify_with_rubyzip!("offset-bundle.zip")
    assert_equal scenario.expected_names, scenario.zip_names
    scenario.items.each do |item|
      assert_equal item.content, scenario.zip_contents[item.archive_name]
      assert_equal final_ledger.committed_entry(item.key)["local_header_offset"],
                   scenario.zip_offsets[item.archive_name]
    end

    gamma_info = scenario.inspection[:entries].find { |entry| entry.name.include?("gamma") }
    assert gamma_info.zip64, "gamma's central directory entry carries a ZIP64 offset extra"
    assert_operator gamma_info.local_header_offset, :>, ZipKit::Resumable::EntryProbe::FOUR_BYTE_MAX_UINT
    assert scenario.inspection[:zip64], "EOCD uses the ZIP64 record/locator"
    assert_operator scenario.inspection[:cdir_offset], :>, ZipKit::Resumable::EntryProbe::FOUR_BYTE_MAX_UINT

    # The materialized archive has a multi-gigabyte apparent size but only the
    # few real sample bytes occupy blocks (sparse simulation).
    assert_operator File.size(scenario.zip_path), :>, 0x1_0000_0000
    stored_bytes = storage.segments.sum { |_offset, bytes| bytes.bytesize }
    assert_operator stored_bytes, :<, 10_000

    # The lost directory receipt still resolves to the same size/directory in
    # the offset (ZIP64) run.
    assert_equal scenario.size_after_cd_landed, scenario.size_after_phase3
    assert_equal scenario.request_count_before_phase3, scenario.request_count_after_phase3
    scenario.assert_prefixes_unchanged!
  end

  # A candidate whose length merely matches must not be accepted: the gate lists
  # the missing evidence (data descriptor + whole-item digest verification).
  def test_evidence_gate_rejects_length_only_candidate_and_lists_missing_evidence
    item = A.sample_items.find { |candidate| candidate.key == "gamma" }
    storage = A.memory_storage
    ledger = ZipKit::Resumable::JobLedger.new(
      path: nil, job_id: A::JOB_ID, archive_path: A::ARCHIVE_PATH, run_id: A::OLD_RUN
    )
    attempt_id = "#{A::JOB_ID}:#{A::OLD_RUN}:gamma:attempt-1"
    ledger.create_attempt!("gamma", attempt_id)

    matching_length_but_wrong_content = ("z" * item.size).b
    header_blob = "".b
    ZipKit::ZipWriter.new.write_local_file_header(
      io: header_blob,
      filename: item.archive_name,
      compressed_size: 0,
      uncompressed_size: 0,
      crc32: 0,
      gp_flags: 0x0008,
      mtime: item.mtime,
      storage_mode: 0
    )

    header_request = "#{attempt_id}:local_header:0"
    ledger.record_append_intent!("gamma", attempt_id, {
      "request_id" => header_request, "purpose" => "local_header", "seq" => 0,
      "expected_end" => 0, "bytesize" => header_blob.bytesize,
      "sha256" => Digest::SHA256.hexdigest(header_blob), "ledger_status" => "held"
    })
    header_receipt = storage.append(
      request_id: header_request, expected_end: 0, bytes: header_blob,
      purpose: "local_header", item_key: "gamma"
    )

    payload_request = "#{attempt_id}:payload:1"
    ledger.record_append_intent!("gamma", attempt_id, {
      "request_id" => payload_request, "purpose" => "payload", "seq" => 1,
      "expected_end" => header_receipt.end_offset,
      "bytesize" => matching_length_but_wrong_content.bytesize,
      "sha256" => Digest::SHA256.hexdigest(matching_length_but_wrong_content),
      "ledger_status" => "held"
    })
    storage.append(
      request_id: payload_request, expected_end: header_receipt.end_offset,
      bytes: matching_length_but_wrong_content, purpose: "payload", item_key: "gamma"
    )

    assert_equal item.size, matching_length_but_wrong_content.bytesize,
                 "the decoy deliberately has exactly the expected length"

    assessment = ZipKit::Resumable::EvidenceGate.new.assess(
      storage: storage, item: item, attempt: ledger.latest_attempt("gamma")
    )
    refute assessment.complete?
    missing = assessment.missing_evidence.join("\n")
    assert_includes missing, "data_descriptor_request"
    assert_includes missing, "whole_item_digest_mismatch"
    assert_nil assessment.entry
  end

  # End-to-end refusal at the exporter level: a poisoned length-matching gamma
  # candidate is recorded as an orphan and replaced by a fresh source fetch;
  # the final directory points only at the new entry.
  def test_exporter_rewrites_unverifiable_candidate_instead_of_accepting_it
    storage = A.memory_storage
    ledger_path = File.join(@workdir, "poison-ledger.json")
    ledger = ZipKit::Resumable::JobLedger.new(
      path: ledger_path, job_id: A::JOB_ID,
      archive_path: A::ARCHIVE_PATH, run_id: A::OLD_RUN
    )
    manifest = ZipKit::Resumable::SourceManifest.new(A.sample_items)
    gamma = manifest["gamma"]

    attempt_id = "#{A::JOB_ID}:#{A::OLD_RUN}:gamma:attempt-1"
    ledger.create_attempt!("gamma", attempt_id)
    decoy_payload = ("q" * gamma.size).b
    decoy_header = "".b
    ZipKit::ZipWriter.new.write_local_file_header(
      io: decoy_header, filename: gamma.archive_name,
      compressed_size: 0, uncompressed_size: 0, crc32: 0,
      gp_flags: 0x0008, mtime: gamma.mtime, storage_mode: 0
    )
    header_request = "#{attempt_id}:local_header:0"
    ledger.record_append_intent!("gamma", attempt_id, {
      "request_id" => header_request, "purpose" => "local_header", "seq" => 0,
      "expected_end" => 0, "bytesize" => decoy_header.bytesize,
      "sha256" => Digest::SHA256.hexdigest(decoy_header), "ledger_status" => "held"
    })
    header_receipt = storage.append(request_id: header_request, expected_end: 0,
                                     bytes: decoy_header, purpose: "local_header", item_key: "gamma")
    payload_request = "#{attempt_id}:payload:1"
    ledger.record_append_intent!("gamma", attempt_id, {
      "request_id" => payload_request, "purpose" => "payload", "seq" => 1,
      "expected_end" => header_receipt.end_offset, "bytesize" => decoy_payload.bytesize,
      "sha256" => Digest::SHA256.hexdigest(decoy_payload), "ledger_status" => "held"
    })
    payload_receipt = storage.append(request_id: payload_request,
                                     expected_end: header_receipt.end_offset,
                                     bytes: decoy_payload, purpose: "payload", item_key: "gamma")
    decoy_end = payload_receipt.end_offset

    exporter = ZipKit::Resumable::ResumableExporter.new(
      storage: storage, ledger: ledger, manifest: manifest,
      source_store: ZipKit::Resumable::PartnerSourceStore.new(manifest, chunk_size: 24)
    )
    gate = exporter.run!
    assert_equal "ready", gate.state
    assert ledger.completed?

    zip_path = File.join(@workdir, "poison-bundle.zip")
    File.binwrite(zip_path, storage.archive_bytes)
    Zip::File.open(zip_path) do |zip_file|
      assert_equal manifest.items.map(&:archive_name), zip_file.entries.map(&:name)
      manifest.items.each { |item| assert_equal item.content, zip_file.read(item.archive_name) }
    end

    new_gamma_offset = ledger.committed_entry("gamma")["local_header_offset"]
    assert_operator new_gamma_offset, :>=, decoy_end,
                    "the accepted gamma is the freshly written entry after the decoy"
    orphan = ledger.item_state("gamma")["orphan_ranges"].last
    assert_equal decoy_end, orphan["end"]
    assert storage.read_at(0, decoy_end) == decoy_header + decoy_payload,
           "the unverifiable bytes are retained in the append-only object, not erased"

    inspection = ZipKit::Resumable::ArchiveInspector.read(storage)
    gamma_info = inspection[:entries].find { |entry| entry.name == gamma.archive_name }
    assert_equal new_gamma_offset, gamma_info.local_header_offset
    refute gamma_info.local_header_offset < decoy_end
  end

  # Storage contract unit checks: conditional end CAS, idempotent request
  # replay, request query, and receipt-loss fault semantics.
  def test_storage_conditional_append_idempotency_and_query
    storage = A.memory_storage

    receipt = storage.append(request_id: "req-1", expected_end: 0, bytes: "abc", purpose: "probe")
    assert_equal 0, receipt.offset
    assert_equal 3, receipt.end_offset
    assert_equal "abc", storage.read_at(0, 3)

    replay = storage.append(request_id: "req-1", expected_end: 0, bytes: "abc", purpose: "probe")
    assert_equal receipt.offset, replay.offset, "same request id replays the landed receipt"

    assert_raises(ZipKit::Resumable::StorageConflict) do
      storage.append(request_id: "req-2", expected_end: 0, bytes: "d", purpose: "probe")
    end

    assert storage.query_request("req-1").landed?
    assert_nil storage.query_request("unknown-request")

    storage.lose_receipt!("req-3")
    error = assert_raises(ZipKit::Resumable::ReceiptLost) do
      storage.append(request_id: "req-3", expected_end: 3, bytes: "xy", purpose: "probe")
    end
    assert_equal "req-3", error.request_id
    assert storage.query_request("req-3").landed?, "the append landed before the receipt was lost"
    assert_equal "xy", storage.read_at(3, 2)
    assert_equal 5, storage.size
  end

  # The original one-shot ZipKit::Streamer write-then-close call path must keep
  # working exactly as before (the new layer is additive).
  def test_original_streamer_direct_write_and_close_remains_usable
    zip_path = File.join(@workdir, "direct-streamer.zip")
    File.open(zip_path, "w+b") do |file|
      ZipKit::Streamer.open(file) do |zip|
        zip.write_stored_file("hello.txt") { |sink| sink << "hello-zipkit" }
        zip.write_deflated_file("data.bin") { |sink| sink << ("abcdefgh" * 100) }
      end
    end

    Zip::File.open(zip_path) do |zip_file|
      assert_equal ["hello.txt", "data.bin"], zip_file.entries.map(&:name)
      assert_equal "hello-zipkit", zip_file.read("hello.txt")
      assert_equal ("abcdefgh" * 100), zip_file.read("data.bin")
    end
  end
end
