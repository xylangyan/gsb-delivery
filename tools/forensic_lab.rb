#!/usr/bin/env ruby
# frozen_string_literal: true

# Reproducible local PStore boundary review.
#
# This script never opens the alleged original business volume.  It creates
# only self-generated Integer/String/Array/ordinary-Hash Marshal samples under
# forensic-review/, exercises the same PStore lock/fast/ultra_safe code paths
# from lib/pstore.rb, and records byte intervals, identities and hashes.

require "json"
require "digest"
require "fileutils"
require "rbconfig"
require_relative "../lib/pstore"

HERE = File.expand_path(__dir__)
WORKSPACE = File.expand_path("..", HERE)
OUT = File.join(WORKSPACE, "forensic-review")
RUNS = File.join(OUT, "runs")
EXHIBITS = File.join(OUT, "exhibits")
SHEETS = File.join(OUT, "operation-sheets")
RESULTS = File.join(OUT, "phase-results")
VERIFY = File.join(OUT, "verification")
PHASE_LOGS = File.join(VERIFY, "phase-logs")
MANIFEST = File.join(OUT, "evidence-manifest.json")

def prepare_dirs
  [OUT, RUNS, EXHIBITS, SHEETS, RESULTS, VERIFY, PHASE_LOGS].each { |dir| FileUtils.mkdir_p(dir) }
end

def json_write(path, object)
  FileUtils.mkdir_p(File.dirname(path))
  File.write(path, JSON.pretty_generate(object) + "\n")
end

def sha256_bytes(bytes)
  Digest::SHA256.hexdigest(bytes)
end

def sha512_bytes(bytes)
  Digest::SHA512.hexdigest(bytes)
end

def sha256_file(path)
  Digest::SHA256.file(path).hexdigest
end

def identity(path)
  stat = File.stat(path)
  birth = begin
    stat.birthtime
  rescue NoMethodError
    nil
  end
  {
    "path" => File.expand_path(path),
    "realpath" => File.realpath(path),
    "dev" => stat.dev,
    "ino" => stat.ino,
    "mode" => format("0%o", stat.mode & 0o7777),
    "size" => stat.size,
    "uid" => stat.uid,
    "gid" => stat.gid,
    "mtime_ns" => stat.mtime.tv_sec * 1_000_000_000 + stat.mtime.tv_nsec,
    "ctime_ns" => stat.ctime.tv_sec * 1_000_000_000 + stat.ctime.tv_nsec,
    "birthtime_ns" => birth ? birth.tv_sec * 1_000_000_000 + birth.tv_nsec : nil
  }
end

def copy_exhibit(source, name)
  destination = File.join(EXHIBITS, name)
  FileUtils.cp(source, destination)
  {
    "name" => name,
    "source_identity" => identity(source),
    "exhibit_identity" => identity(destination),
    "sha256" => sha256_file(destination)
  }
end

def fingerprint_value(value)
  bytes = Marshal.dump(value)
  {
    "ruby_class" => value.class.name,
    "marshal_bytes" => bytes.bytesize,
    "sha256" => sha256_bytes(bytes),
    "string_prefix" => value.is_a?(String) ? value[0, 32] : nil
  }
end

def interval_row(name, start_byte, end_byte, bytes, notes = {})
  {
    "name" => name,
    "half_open_interval" => [start_byte, end_byte],
    "one_based_inclusive_range" => [start_byte + 1, end_byte],
    "length" => end_byte - start_byte,
    "sha256" => sha256_bytes(bytes),
    **notes
  }
end

def write_operation_sheet(file_name, role, pid, events, extra = {})
  json_write(File.join(SHEETS, file_name), {
    "case_id" => "GSB1109-PERSONAL-60012-LOCAL-MARSHAL-SAMPLE",
    "role" => role,
    "actual_ruby_process_pid" => pid,
    "sample_policy" => "Only self-generated Integer, String, Array and ordinary Hash values are marshalled.",
    "order_policy" => "Each process has a fixed internal event order. Cross-process wall-clock/log order is not treated as a total order.",
    "events" => events,
    **extra
  })
end

def read_only_reopen(path)
  observed = nil
  PStore.new(path).transaction(true) do |store|
    table = store.roots.each_with_object({}) { |key, hash| hash[key] = store[key] }
    observed = {
      "ok" => true,
      "keys" => store.keys,
      "table_fingerprint" => fingerprint_value(table),
      "short_field_fingerprint" => fingerprint_value(store["short_field"]),
      "other_cell_fingerprint" => fingerprint_value(store["other_cell"]),
      "short_field_value" => store["short_field"],
      "other_cell_value" => store["other_cell"]
    }
  end
  observed
rescue => error
  { "ok" => false, "error_class" => error.class.name, "message" => error.message }
end

LEDGER_ENTRIES = Array.new(72) do |index|
  sequence = index + 1
  {
    "seq" => sequence,
    "receipt" => format("RCPT-1109-%04d", sequence),
    "amount_cents" => 1000 + sequence * 37,
    "note" => format("long-original-ledger-line-%04d-", sequence) + ("q" * 48)
  }
end

ORIGINAL_TABLE = {
  "case_id" => "GSB1109-PERSONAL-60012-LOCAL-SAMPLE",
  "format" => "self-generated-marshal-only",
  "schema_version" => 1,
  "ledger" => LEDGER_ENTRIES,
  "short_field" => "P1-SHORTEN-FIELD-ORIGINAL-" + ("Z" * 1500),
  "other_cell" => "OLD-OTHER-CELL",
  "checkpoint" => 7
}.freeze

P1_TABLE = ORIGINAL_TABLE.dup
P1_TABLE["short_field"] = "P1-SHORT-OK"

P2_TABLE = ORIGINAL_TABLE.dup
P2_TABLE["other_cell"] = "P2-ULTRA-NEW-OTHER-CELL-20261205"

CONTROL_C_TABLE = ORIGINAL_TABLE.dup
CONTROL_C_TABLE["short_field"] = "C-CONTROL-PREFIX-COMPLETE"

PRE_SAME_TABLE = {
  "case_id" => "same-marshal-control",
  "numbers" => [1, 2, 3, 4, 5, 6],
  "text" => "OLD-SAME-MARSHAL-TEXT-" + ("q" * 420),
  "cell" => { "kind" => "ordinary-hash", "items" => ["alpha", "beta", "gamma"] }
}.freeze

SAME_TABLE = PRE_SAME_TABLE.dup
SAME_TABLE["text"] = "SAME-MARSHAL-VALUE-" + ("m" * 220)

class BoundaryStop < StandardError; end

class LockTracePStore < PStore
  attr_accessor :trace

  def open_and_lock_file(filename, read_only)
    file = super
    @trace << {
      "phase" => "lock_acquired",
      "read_only" => read_only,
      "path" => filename,
      "dev" => file.stat.dev,
      "ino" => file.stat.ino,
      "mode" => format("0%o", file.stat.mode & 0o7777)
    }
    file
  end

  def save_data(original_checksum, original_file_size, file)
    new_data = dump(@table)
    new_checksum = Digest::SHA512.digest(new_data)
    @trace << {
      "phase" => "save_data_decision",
      "original_file_size" => original_file_size,
      "new_data_bytes" => new_data.bytesize,
      "size_equal" => new_data.bytesize == original_file_size,
      "checksum_algorithm" => "SHA512",
      "checksum_equal" => new_checksum == original_checksum,
      "pstore_skip_write" => new_data.bytesize == original_file_size && new_checksum == original_checksum
    }
    super
  end
end

class FastBoundaryPStore < LockTracePStore
  def save_data_with_fast_strategy(data, file)
    @trace << { "phase" => "fast_begin", "data_bytes" => data.bytesize, "file_size_at_begin" => file.size }
    file.rewind
    written = file.write(data)
    @trace << {
      "phase" => "fast_complete_prefix_write",
      "written_return" => written,
      "expected_bytes" => data.bytesize,
      "write_complete" => written == data.bytesize,
      "truncate_called" => false
    }
    raise BoundaryStop, "full new prefix reached the formal path; truncate boundary not executed"
  end
end

class FastCommitTracePStore < LockTracePStore
  def save_data_with_fast_strategy(data, file)
    @trace << { "phase" => "fast_begin", "data_bytes" => data.bytesize }
    file.rewind
    written = file.write(data)
    @trace << { "phase" => "fast_write", "written_return" => written, "expected_bytes" => data.bytesize }
    file.truncate(data.bytesize)
    @trace << {
      "phase" => "fast_truncate",
      "truncated_to" => data.bytesize,
      "final_file_size" => file.size
    }
  end
end

class UltraBoundaryPStore < LockTracePStore
  def save_data_with_atomic_file_rename_strategy(data, file)
    temp_filename = "#{@filename}.tmp.#{Process.pid}.#{rand 1_000_000}"
    temp_file = File.new(
      temp_filename,
      mode: IO::WRONLY | IO::CREAT | IO::TRUNC | IO::BINARY,
      encoding: Encoding::ASCII_8BIT,
      perm: 0o000
    )
    begin
      temp_file.flock(File::LOCK_EX)
      written = temp_file.write(data)
      temp_file.flush
      mode_before_chmod = temp_file.stat.mode & 0o7777
      temp_file.chmod(file.stat.mode)
      mode_after_chmod = temp_file.stat.mode & 0o7777
      @trace << {
        "phase" => "ultra_temp_complete_before_rename",
        "temp_path" => temp_filename,
        "temp_dev" => temp_file.stat.dev,
        "temp_ino" => temp_file.stat.ino,
        "temp_bytes" => data.bytesize,
        "written_return" => written,
        "write_complete" => written == data.bytesize,
        "mode_created" => format("0%o", mode_before_chmod),
        "mode_after_chmod" => format("0%o", mode_after_chmod),
        "rename_called" => false
      }
      raise BoundaryStop, "ultra_safe temporary copy is complete; rename boundary not executed"
    ensure
      temp_file.close
    end
  end
end

class UltraCommitTracePStore < LockTracePStore
  def save_data_with_atomic_file_rename_strategy(data, file)
    temp_filename = "#{@filename}.tmp.#{Process.pid}.#{rand 1_000_000}"
    temp_file = File.new(
      temp_filename,
      mode: IO::WRONLY | IO::CREAT | IO::TRUNC | IO::BINARY,
      encoding: Encoding::ASCII_8BIT,
      perm: 0o000
    )
    begin
      temp_file.flock(File::LOCK_EX)
      written = temp_file.write(data)
      temp_file.flush
      mode_before_chmod = temp_file.stat.mode & 0o7777
      temp_file.chmod(file.stat.mode)
      mode_after_chmod = temp_file.stat.mode & 0o7777
      @trace << {
        "phase" => "ultra_temp_complete_before_rename",
        "temp_path" => temp_filename,
        "temp_dev" => temp_file.stat.dev,
        "temp_ino" => temp_file.stat.ino,
        "temp_bytes" => data.bytesize,
        "written_return" => written,
        "write_complete" => written == data.bytesize,
        "mode_created" => format("0%o", mode_before_chmod),
        "mode_after_chmod" => format("0%o", mode_after_chmod),
        "rename_called" => false
      }
      File.rename(temp_filename, @filename)
      @trace << {
        "phase" => "ultra_rename_completed",
        "temp_path" => temp_filename,
        "formal_path" => @filename,
        "temp_ino_at_rename" => temp_file.stat.ino,
        "formal_ino_after_rename" => File.stat(@filename).ino,
        "rename_called" => true
      }
    rescue Exception
      File.unlink(temp_file) rescue nil
      raise
    ensure
      temp_file.close
    end
  end
end

def phase_baseline
  prepare_dirs
  path = File.join(RUNS, "baseline", "original.pstore")
  FileUtils.rm_f(path)
  FileUtils.mkdir_p(File.dirname(path))
  store = PStore.new(path)
  store.transaction do |transaction|
    ORIGINAL_TABLE.each { |key, value| transaction[key] = value }
  end

  bytes = File.binread(path)
  expected = Marshal.dump(ORIGINAL_TABLE)
  raise "baseline Marshal bytes do not match generated sample" unless bytes == expected

  File.binwrite(File.join(EXHIBITS, "00-original-ledger-O.pstore"), bytes)
  File.binwrite(File.join(EXHIBITS, "canonical-P1-A.marshal"), Marshal.dump(P1_TABLE))
  File.binwrite(File.join(EXHIBITS, "canonical-P2-B.marshal"), Marshal.dump(P2_TABLE))
  File.binwrite(File.join(EXHIBITS, "canonical-C.marshal"), Marshal.dump(CONTROL_C_TABLE))
  File.binwrite(File.join(EXHIBITS, "canonical-S.marshal"), Marshal.dump(SAME_TABLE))

  result = {
    "phase" => "baseline-original-ledger",
    "pid" => Process.pid,
    "path_identity" => identity(path),
    "marshal_bytes" => bytes.bytesize,
    "sha256" => sha256_bytes(bytes),
    "sha512" => sha512_bytes(bytes),
    "marshal_matches_generated_table" => true,
    "sample_fingerprint" => fingerprint_value(ORIGINAL_TABLE)
  }
  json_write(File.join(RESULTS, "baseline.json"), result)
  puts "baseline OK size=#{bytes.bytesize} sha256=#{result["sha256"]}"
end

def phase_p1
  prepare_dirs
  baseline_path = File.join(RUNS, "baseline", "original.pstore")
  dir = File.join(RUNS, "p1-fast")
  path = File.join(dir, "formal.pstore")
  FileUtils.mkdir_p(dir)
  FileUtils.cp(baseline_path, path)

  before = identity(path)
  original_bytes = File.binread(path)
  new_bytes = Marshal.dump(P1_TABLE)
  original_length = original_bytes.bytesize
  new_length = new_bytes.bytesize
  raise "P1 sample is not shorter" unless new_length < original_length

  trace = []
  store = FastBoundaryPStore.new(path, ultra_safe: false)
  store.trace = trace
  boundary_message = nil
  begin
    store.transaction do |transaction|
      transaction["short_field"] = P1_TABLE["short_field"]
    end
  rescue BoundaryStop => error
    boundary_message = error.message
  end

  after = identity(path)
  frozen = File.binread(path)
  prefix = frozen.byteslice(0, new_length)
  stale_tail = frozen.byteslice(new_length, original_length - new_length)
  expected_tail = original_bytes.byteslice(new_length, original_length - new_length)

  assertions = {
    "boundary_stop_reached" => !boundary_message.nil?,
    "formal_size_still_original_length_no_truncate" => after["size"] == original_length,
    "prefix_interval_is_complete_P1_A" => prefix == new_bytes,
    "tail_interval_matches_original_O_at_same_offsets" => stale_tail == expected_tail,
    "fast_strategy_kept_same_inode" => before["dev"] == after["dev"] && before["ino"] == after["ino"],
    "truncate_event_absent" => trace.none? { |event| event["phase"] == "fast_truncate" }
  }

  readonly = read_only_reopen(path)
  whole_marshal = Marshal.load(frozen)
  exhibit_formal = copy_exhibit(path, "E1-formal-fast-prefix-copy.bin")
  File.binwrite(File.join(EXHIBITS, "E1a-new-prefix-A-[0-#{new_length}).bin"), prefix)
  File.binwrite(File.join(EXHIBITS, "E1b-stale-O-tail-[#{new_length}-#{original_length}).bin"), stale_tail)

  sheet_events = [
    { "seq" => 1, "process_local" => "P1", "op" => "PStore.new", "mode" => "fast/ultra_safe=false" },
    { "seq" => 2, "op" => "transaction(read_only=false)" },
    { "seq" => 3, "op" => "open_and_lock_file", "lock" => "LOCK_EX on formal inode", "identity" => { "dev" => before["dev"], "ino" => before["ino"] } },
    { "seq" => 4, "op" => "load_data", "base_bytes" => original_length, "base_sha256" => sha256_bytes(original_bytes) },
    { "seq" => 5, "op" => "block assignment", "key" => "short_field", "new_value_fingerprint" => fingerprint_value(P1_TABLE["short_field"]) },
    { "seq" => 6, "op" => "Marshal.dump(table)", "new_bytes" => new_length, "new_sha256" => sha256_bytes(new_bytes) },
    *trace.map { |event| { "seq" => nil, **event } },
    { "seq" => 7, "op" => "WORK-ORDER BOUNDARY", "action" => "stop after complete write, before truncate", "boundary_message" => boundary_message }
  ]
  write_operation_sheet("P1-fast-shorten-operation-sheet.json", "P1-fast-shorten-field", Process.pid, sheet_events, {
    "requested_transaction" => "shorten short_field while preserving every other original cell",
    "cross_process_clock" => "No global order with P2 is inferred from these local events alone.",
    "observed_material" => "complete A prefix at [0,#{new_length}); unchanged O tail at [#{new_length},#{original_length})"
  })

  result = {
    "phase" => "p1-fast-prefix-before-truncate",
    "pid" => Process.pid,
    "boundary_message" => boundary_message,
    "path_identity_before" => before,
    "path_identity_after" => after,
    "lengths" => { "original_O" => original_length, "new_A" => new_length, "frozen_formal" => frozen.bytesize },
    "hashes" => {
      "original_O_sha256" => sha256_bytes(original_bytes),
      "new_A_sha256" => sha256_bytes(new_bytes),
      "frozen_formal_sha256" => sha256_bytes(frozen),
      "prefix_sha256" => sha256_bytes(prefix),
      "stale_tail_sha256" => sha256_bytes(stale_tail)
    },
    "intervals" => [
      interval_row("P1 complete new prefix A", 0, new_length, prefix, "equals" => "canonical-P1-A.marshal"),
      interval_row("Unchanged stale tail from original O", new_length, original_length, stale_tail, "equals_original_substring" => true),
      interval_row("Whole frozen formal path copy", 0, original_length, frozen)
    ],
    "trace" => trace,
    "readonly_reopen_of_whole_mixed_file" => readonly,
    "whole_string_marshal_load_returns" => {
      "keys" => whole_marshal.keys,
      "short_field_fingerprint" => fingerprint_value(whole_marshal["short_field"]),
      "other_cell_fingerprint" => fingerprint_value(whole_marshal["other_cell"])
    },
    "exhibit_formal" => exhibit_formal,
    "assertions" => assertions,
    "all_passed" => assertions.values.all?
  }
  json_write(File.join(RESULTS, "p1.json"), result)
  puts "P1 OK A=#{new_length} O=#{original_length} all_passed=#{result["all_passed"]}"
end

def phase_p2
  prepare_dirs
  baseline_path = File.join(RUNS, "baseline", "original.pstore")
  dir = File.join(RUNS, "p2-ultra")
  path = File.join(dir, "formal.pstore")
  FileUtils.mkdir_p(dir)
  FileUtils.cp(baseline_path, path)

  before_formal = identity(path)
  original_bytes = File.binread(path)
  new_bytes = Marshal.dump(P2_TABLE)
  original_length = original_bytes.bytesize
  new_length = new_bytes.bytesize

  trace = []
  store = UltraBoundaryPStore.new(path, ultra_safe: true)
  store.trace = trace
  boundary_message = nil
  begin
    store.transaction do |transaction|
      transaction["other_cell"] = P2_TABLE["other_cell"]
    end
  rescue BoundaryStop => error
    boundary_message = error.message
  end

  temp_event = trace.find { |event| event["phase"] == "ultra_temp_complete_before_rename" }
  raise "missing ultra temp event" unless temp_event
  temp_path = temp_event["temp_path"]
  temp_identity_after_close = identity(temp_path)
  temp_bytes = File.binread(temp_path)
  formal_after = identity(path)
  formal_bytes = File.binread(path)

  assertions = {
    "boundary_stop_reached" => !boundary_message.nil?,
    "temp_copy_complete_and_equals_P2_B" => temp_bytes == new_bytes,
    "temp_length_matches_marshal" => temp_bytes.bytesize == new_length,
    "formal_still_equals_original_O" => formal_bytes == original_bytes,
    "formal_path_inode_unchanged_no_rename" => before_formal["dev"] == formal_after["dev"] && before_formal["ino"] == formal_after["ino"],
    "rename_event_absent" => trace.none? { |event| event.key?("rename_called") && event["rename_called"] },
    "temp_flock_was_exclusive" => trace.any? { |event| event["phase"] == "lock_acquired" && event["read_only"] == false }
  }

  readonly_formal = read_only_reopen(path)
  readonly_temp = read_only_reopen(temp_path)
  exhibit_temp = copy_exhibit(temp_path, "E2-ultra-temp-complete-copy.bin")
  exhibit_formal = copy_exhibit(path, "E2-formal-still-original-old-tail.bin")

  sheet_events = [
    { "seq" => 1, "process_local" => "P2", "op" => "PStore.new", "mode" => "ultra_safe=true" },
    { "seq" => 2, "op" => "transaction(read_only=false)" },
    { "seq" => 3, "op" => "open_and_lock_file", "lock" => "LOCK_EX on formal inode", "identity" => { "dev" => before_formal["dev"], "ino" => before_formal["ino"] } },
    { "seq" => 4, "op" => "load_data", "base_bytes" => original_length, "base_sha256" => sha256_bytes(original_bytes) },
    { "seq" => 5, "op" => "block assignment", "key" => "other_cell", "new_value" => P2_TABLE["other_cell"] },
    { "seq" => 6, "op" => "Marshal.dump(table)", "new_bytes" => new_length, "new_sha256" => sha256_bytes(new_bytes) },
    *trace.map { |event| { "seq" => nil, **event } },
    { "seq" => 7, "op" => "WORK-ORDER BOUNDARY", "action" => "temp complete, flush/chmod done; stop before File.rename", "boundary_message" => boundary_message }
  ]
  write_operation_sheet("P2-ultra-change-other-cell-operation-sheet.json", "P2-ultra-change-other-cell", Process.pid, sheet_events, {
    "requested_transaction" => "change only other_cell; retain the long original short_field",
    "publication_point" => "File.rename(temp_filename, @filename) is the ultra_safe formal-path publication boundary",
    "cross_process_clock" => "No global order with P1 is inferred from these local events alone.",
    "observed_material" => "complete temp B at its own inode; formal path still points to O"
  })

  result = {
    "phase" => "p2-ultra-temp-before-rename",
    "pid" => Process.pid,
    "boundary_message" => boundary_message,
    "formal_identity_before" => before_formal,
    "formal_identity_after" => formal_after,
    "temp_identity_after_close" => temp_identity_after_close,
    "lengths" => { "original_O" => original_length, "new_B" => new_length, "temp" => temp_bytes.bytesize, "formal" => formal_bytes.bytesize },
    "hashes" => {
      "original_O_sha256" => sha256_bytes(original_bytes),
      "new_B_sha256" => sha256_bytes(new_bytes),
      "temp_sha256" => sha256_bytes(temp_bytes),
      "formal_sha256" => sha256_bytes(formal_bytes)
    },
    "intervals" => [
      interval_row("Complete ultra_safe temporary transaction B", 0, new_length, temp_bytes),
      interval_row("Formal path still original O", 0, original_length, formal_bytes)
    ],
    "trace" => trace,
    "readonly_reopen_formal" => readonly_formal,
    "readonly_reopen_temp" => readonly_temp,
    "exhibit_temp" => exhibit_temp,
    "exhibit_formal" => exhibit_formal,
    "assertions" => assertions,
    "all_passed" => assertions.values.all?
  }
  json_write(File.join(RESULTS, "p2.json"), result)
  puts "P2 OK B=#{new_length} O=#{original_length} all_passed=#{result["all_passed"]}"
end

def phase_ultra_complete
  prepare_dirs
  baseline_path = File.join(RUNS, "baseline", "original.pstore")
  dir = File.join(RUNS, "ultra-complete")
  path = File.join(dir, "formal.pstore")
  FileUtils.mkdir_p(dir)
  FileUtils.cp(baseline_path, path)

  before = identity(path)
  expected_bytes = Marshal.dump(P2_TABLE)
  trace = []
  store = UltraCommitTracePStore.new(path, ultra_safe: true)
  store.trace = trace
  store.transaction { |transaction| transaction["other_cell"] = P2_TABLE["other_cell"] }

  after = identity(path)
  final_bytes = File.binread(path)
  temp_event = trace.find { |event| event["phase"] == "ultra_temp_complete_before_rename" }
  rename_event = trace.find { |event| event["phase"] == "ultra_rename_completed" }
  temp_path = temp_event["temp_path"]
  readonly_final = read_only_reopen(path)
  exhibit = copy_exhibit(path, "E6-ultra-completed-B-after-rename.pstore")
  write_operation_sheet("P5-ultra-complete-rename-control-sheet.json", "P5-ultra-complete-rename-control", Process.pid, [
    { "seq" => 1, "op" => "open formal O with ultra_safe=true", "identity" => { "ino" => before["ino"], "size" => before["size"] } },
    { "seq" => 2, "op" => "change other_cell to P2 value" },
    *trace
  ], {
    "requested_transaction" => "Same B value as interrupted P2, but allow the actual rename boundary.",
    "publication_point" => "File.rename completed; formal path inode must become temporary inode."
  })

  assertions = {
    "final_formal_bytes_equal_B" => final_bytes == expected_bytes,
    "readonly_final_returns_B" => readonly_final["ok"] == true && readonly_final["other_cell_value"] == P2_TABLE["other_cell"],
    "rename_trace_present" => !rename_event.nil? && rename_event["rename_called"] == true,
    "formal_inode_changed_by_rename" => before["ino"] != after["ino"],
    "formal_inode_equals_temp_inode" => after["ino"] == rename_event["formal_ino_after_rename"] && after["ino"] == temp_event["temp_ino"],
    "temporary_path_no_longer_exists" => !File.exist?(temp_path),
    "completed_ultra_bytes_equal_interrupted_E2_B" => final_bytes == File.binread(File.join(EXHIBITS, "E2-ultra-temp-complete-copy.bin"))
  }
  result = {
    "phase" => "ultra-complete-rename-positive-control",
    "pid" => Process.pid,
    "before_identity" => before,
    "after_identity" => after,
    "temp_event" => temp_event,
    "rename_event" => rename_event,
    "hashes" => { "B_sha256" => sha256_bytes(expected_bytes), "final_formal_sha256" => sha256_bytes(final_bytes) },
    "readonly_final" => readonly_final,
    "trace" => trace,
    "exhibit" => exhibit,
    "assertions" => assertions,
    "all_passed" => assertions.values.all?
  }
  json_write(File.join(RESULTS, "ultra-complete.json"), result)
  puts "ultra-complete OK ino #{before["ino"]} -> #{after["ino"]} all_passed=#{result["all_passed"]}"
end

def phase_control
  prepare_dirs
  dir = File.join(RUNS, "control-prefix-equals-completed")
  FileUtils.mkdir_p(dir)
  completed_path = File.join(dir, "completed-C.pstore")
  interrupted_path = File.join(dir, "interrupted-prefix-tail-formal.pstore")
  partial_splice_path = File.join(dir, "partial-shared-k-splice-over-O-tail.bin")
  partial_only_path = File.join(dir, "partial-only-k-incomplete.marshal")
  baseline_path = File.join(RUNS, "baseline", "original.pstore")

  FileUtils.rm_f(completed_path)
  PStore.new(completed_path).transaction do |transaction|
    CONTROL_C_TABLE.each { |key, value| transaction[key] = value }
  end
  completed_bytes = File.binread(completed_path)
  c_bytes = Marshal.dump(CONTROL_C_TABLE)
  raise "completed C mismatch" unless completed_bytes == c_bytes

  FileUtils.cp(baseline_path, interrupted_path)
  trace = []
  store = FastBoundaryPStore.new(interrupted_path, ultra_safe: false)
  store.trace = trace
  begin
    store.transaction { |transaction| transaction["short_field"] = CONTROL_C_TABLE["short_field"] }
  rescue BoundaryStop
    nil
  end
  interrupted_bytes = File.binread(interrupted_path)
  prefix_c = interrupted_bytes.byteslice(0, c_bytes.bytesize)
  strict_complete = interrupted_bytes.bytesize == c_bytes.bytesize && interrupted_bytes == c_bytes

  readonly_interrupted = read_only_reopen(interrupted_path)
  readonly_completed = read_only_reopen(completed_path)

  original_bytes = File.binread(baseline_path)

  shared_k = c_bytes.index("short_field") - 24
  raise "shared partial count is out of range" unless shared_k > 0 && shared_k < c_bytes.bytesize
  raise "selected shared prefix must be identical in O and C" unless
    c_bytes.byteslice(0, shared_k) == original_bytes.byteslice(0, shared_k)

  FileUtils.cp(baseline_path, partial_splice_path)
  File.open(partial_splice_path, "r+b") do |io|
    io.rewind
    io.write(c_bytes.byteslice(0, shared_k))
  end
  shared_splice_bytes = File.binread(partial_splice_path)
  readonly_shared_splice = read_only_reopen(partial_splice_path)

  partial_only_k = c_bytes.bytesize - 64
  partial_only_prefix = c_bytes.byteslice(0, partial_only_k)
  File.binwrite(partial_only_path, partial_only_prefix)
  partial_only_bytes = File.binread(partial_only_path)
  partial_only_load = begin
    Marshal.load(partial_only_bytes)
    { "loads" => true }
  rescue => error
    { "loads" => false, "error_class" => error.class.name, "message" => error.message }
  end

  exhibit_interrupted = copy_exhibit(interrupted_path, "E3-control-interrupted-prefix-equals-C.bin")
  exhibit_completed = copy_exhibit(completed_path, "E3-control-completed-C.pstore")
  File.binwrite(File.join(EXHIBITS, "E3-control-prefix-C-extracted.bin"), prefix_c)
  exhibit_partial_splice = copy_exhibit(partial_splice_path, "E3b-partial-shared-k-splice-equals-old-O.bin")
  exhibit_partial_only = copy_exhibit(partial_only_path, "E3c-partial-only-k-incomplete-marshal.bin")

  assertions = {
    "interrupted_prefix_byte_identical_to_completed_C" => prefix_c == completed_bytes,
    "readonly_reopen_interrupted_succeeds" => readonly_interrupted["ok"] == true,
    "strict_fast_completion_predicate_false" => strict_complete == false,
    "shared_partial_k_prefix_is_identical_in_O_and_C" =>
      c_bytes.byteslice(0, shared_k) == original_bytes.byteslice(0, shared_k),
    "shared_partial_splice_is_byte_identical_to_old_O" => shared_splice_bytes == original_bytes,
    "shared_partial_splice_readonly_reopens_old_O" =>
      readonly_shared_splice["ok"] == true &&
      readonly_shared_splice["other_cell_value"] == "OLD-OTHER-CELL" &&
      readonly_shared_splice["short_field_value"] == ORIGINAL_TABLE["short_field"],
    "partial_only_k_file_is_exact_prefix" => partial_only_bytes == partial_only_prefix,
    "partial_only_k_marshal_does_not_load" => partial_only_load["loads"] == false
  }

  result = {
    "phase" => "control-prefix-identical-to-completed-transaction",
    "pid" => Process.pid,
    "c_length" => c_bytes.bytesize,
    "shared_partial_write_count_k" => shared_k,
    "partial_only_write_count_k" => partial_only_k,
    "hashes" => {
      "completed_C_sha256" => sha256_bytes(completed_bytes),
      "prefix_C_sha256" => sha256_bytes(prefix_c),
      "interrupted_whole_sha256" => sha256_bytes(interrupted_bytes),
      "old_O_sha256" => sha256_bytes(original_bytes),
      "shared_partial_splice_sha256" => sha256_bytes(shared_splice_bytes),
      "partial_only_k_sha256" => sha256_bytes(partial_only_bytes)
    },
    "intervals" => [
      interval_row("Completed transaction C", 0, c_bytes.bytesize, completed_bytes),
      interval_row("Identical complete C prefix inside interrupted formal", 0, c_bytes.bytesize, prefix_c),
      interval_row("Stale O tail after C prefix", c_bytes.bytesize, interrupted_bytes.bytesize, interrupted_bytes.byteslice(c_bytes.bytesize..)),
      interval_row("Shared prefix written by specified partial count k_shared", 0, shared_k, c_bytes.byteslice(0, shared_k)),
      interval_row("Splice after shared partial write is still byte-identical to O", 0, original_bytes.bytesize, shared_splice_bytes),
      interval_row("Isolated specified partial prefix k_only", 0, partial_only_k, partial_only_bytes)
    ],
    "readonly_interrupted" => readonly_interrupted,
    "readonly_completed" => readonly_completed,
    "readonly_shared_partial_splice" => readonly_shared_splice,
    "partial_only_load_result" => partial_only_load,
    "exhibit_interrupted" => exhibit_interrupted,
    "exhibit_completed" => exhibit_completed,
    "exhibit_partial_splice" => exhibit_partial_splice,
    "exhibit_partial_only" => exhibit_partial_only,
    "assertions" => assertions,
    "all_passed" => assertions.values.all?,
    "interpretation" => "A successful read-only Marshal/PStore reopen proves the parseable prefix/value exists; it does not prove that fast truncate or ultra rename completed, nor which intended transaction produced the bytes."
  }
  json_write(File.join(RESULTS, "control.json"), result)
  puts "control OK c=#{c_bytes.bytesize} shared_k=#{shared_k} partial_only_k=#{partial_only_k} all_passed=#{result["all_passed"]}"
end

def phase_same_init
  prepare_dirs
  path = File.join(RUNS, "same-marshal", "formal.pstore")
  FileUtils.mkdir_p(File.dirname(path))
  FileUtils.rm_f(path)
  PStore.new(path).transaction do |transaction|
    PRE_SAME_TABLE.each { |key, value| transaction[key] = value }
  end
  bytes = File.binread(path)
  expected = Marshal.dump(PRE_SAME_TABLE)
  raise "pre-S marshal mismatch" unless bytes == expected
  result = { "phase" => "same-marshal-init-pre-S", "pid" => Process.pid, "path_identity" => identity(path), "bytes" => bytes.bytesize, "sha256" => sha256_bytes(bytes) }
  json_write(File.join(RESULTS, "same-init.json"), result)
  puts "same-init OK"
end

def phase_same_write
  prepare_dirs
  path = File.join(RUNS, "same-marshal", "formal.pstore")
  before = identity(path)
  pre_bytes = File.binread(path)
  same_bytes = Marshal.dump(SAME_TABLE)
  trace = []
  store = FastCommitTracePStore.new(path)
  store.trace = trace
  store.transaction { |transaction| transaction["text"] = SAME_TABLE["text"] }
  after = identity(path)
  final_bytes = File.binread(path)
  assertions = {
    "write_transaction_final_bytes_equal_S" => final_bytes == same_bytes,
    "fast_write_and_truncate_trace_present" => trace.any? { |event| event["phase"] == "fast_write" } && trace.any? { |event| event["phase"] == "fast_truncate" },
    "fast_strategy_same_inode" => before["dev"] == after["dev"] && before["ino"] == after["ino"],
    "truncate_reached_S_length" => after["size"] == same_bytes.bytesize
  }
  exhibit = copy_exhibit(path, "E4-S-after-real-fast-write.pstore")
  write_operation_sheet("P3-same-value-real-write-sheet.json", "P3-same-Marshal-value-write", Process.pid, [
    { "seq" => 1, "op" => "open formal pre-S", "identity" => { "ino" => before["ino"], "size" => before["size"] } },
    { "seq" => 2, "op" => "assign text to S value" },
    { "seq" => 3, "op" => "fast rewind/write/truncate", "s_bytes" => same_bytes.bytesize },
    *trace
  ], { "forms_marshal_value" => "S", "note" => "This transaction performs the actual write that first publishes S on this path." })
  result = {
    "phase" => "same-marshal-write-S",
    "pid" => Process.pid,
    "before_identity" => before,
    "after_identity" => after,
    "pre_sha256" => sha256_bytes(pre_bytes),
    "S_sha256" => sha256_bytes(same_bytes),
    "final_sha256" => sha256_bytes(final_bytes),
    "trace" => trace,
    "exhibit" => exhibit,
    "assertions" => assertions,
    "all_passed" => assertions.values.all?
  }
  json_write(File.join(RESULTS, "same-write.json"), result)
  puts "same-write OK all_passed=#{result["all_passed"]}"
end

def phase_same_skip
  prepare_dirs
  path = File.join(RUNS, "same-marshal", "formal.pstore")
  before = identity(path)
  before_bytes = File.binread(path)
  same_bytes = Marshal.dump(SAME_TABLE)
  raise "path is not S before skip phase" unless before_bytes == same_bytes

  trace = []
  store = LockTracePStore.new(path)
  store.trace = trace
  store.transaction do |transaction|
    trace << { "phase" => "block_reads", "keys" => transaction.keys }
    transaction["text"]
  end
  after = identity(path)
  after_bytes = File.binread(path)
  save_event = trace.find { |event| event["phase"] == "save_data_decision" }
  strategy_events = trace.select { |event| %w[fast_begin fast_write fast_truncate ultra_temp_complete_before_rename].include?(event["phase"]) }
  assertions = {
    "loaded_bytes_are_S" => before_bytes == same_bytes,
    "pstore_reports_skip_write" => save_event && save_event["pstore_skip_write"] == true,
    "no_save_strategy_write_event" => strategy_events.empty?,
    "file_bytes_unchanged" => after_bytes == before_bytes,
    "file_identity_unchanged" => before["dev"] == after["dev"] && before["ino"] == after["ino"]
  }
  exhibit = copy_exhibit(path, "E5-S-second-transaction-skip-write.pstore")
  write_operation_sheet("P4-same-value-skip-write-sheet.json", "P4-same-Marshal-value-skip", Process.pid, [
    { "seq" => 1, "op" => "open and LOCK_EX existing S formal" },
    { "seq" => 2, "op" => "read keys and text inside read-write transaction; no net table change" },
    { "seq" => 3, "op" => "save_data compares dumped S with original size and SHA512" },
    *trace
  ], { "forms_marshal_value" => "S", "note" => "PStore skips all fast/ultra writes when size and checksum match." })
  result = {
    "phase" => "same-marshal-second-transaction-skip",
    "pid" => Process.pid,
    "before_identity" => before,
    "after_identity" => after,
    "S_sha256" => sha256_bytes(same_bytes),
    "before_sha256" => sha256_bytes(before_bytes),
    "after_sha256" => sha256_bytes(after_bytes),
    "save_decision" => save_event,
    "write_strategy_events" => strategy_events,
    "trace" => trace,
    "exhibit" => exhibit,
    "assertions" => assertions,
    "all_passed" => assertions.values.all?
  }
  json_write(File.join(RESULTS, "same-skip.json"), result)
  puts "same-skip OK skip=#{save_event&.[]("pstore_skip_write")} all_passed=#{result["all_passed"]}"
end

def phase_pair
  prepare_dirs
  baseline_path = File.join(RUNS, "baseline", "original.pstore")
  dir = File.join(RUNS, "pair-reconstruction")
  FileUtils.mkdir_p(dir)
  claimed_dir = File.join(EXHIBITS, "claimed-pair")
  FileUtils.mkdir_p(claimed_dir)

  legal_path = File.join(dir, "legal-P2-then-P1-formal.pstore")
  FileUtils.cp(baseline_path, legal_path)
  p2_trace = []
  p2_store = UltraBoundaryPStore.new(legal_path, ultra_safe: true)
  p2_store.trace = p2_trace
  begin
    p2_store.transaction { |transaction| transaction["other_cell"] = P2_TABLE["other_cell"] }
  rescue BoundaryStop
    nil
  end
  legal_temp = p2_trace.find { |event| event["phase"] == "ultra_temp_complete_before_rename" }["temp_path"]

  p1_trace = []
  p1_store = FastBoundaryPStore.new(legal_path, ultra_safe: false)
  p1_store.trace = p1_trace
  begin
    p1_store.transaction { |transaction| transaction["short_field"] = P1_TABLE["short_field"] }
  rescue BoundaryStop
    nil
  end

  legal_formal_bytes = File.binread(legal_path)
  legal_temp_bytes = File.binread(legal_temp)
  FileUtils.cp(legal_path, File.join(claimed_dir, "formal-path-copy-E1-state.bin"))
  FileUtils.cp(legal_temp, File.join(claimed_dir, "temp-copy-E2-state.bin"))

  conflict_path = File.join(dir, "conflict-P1-then-P2-same-path.pstore")
  FileUtils.cp(baseline_path, conflict_path)
  conflict_p1_trace = []
  conflict_p1 = FastBoundaryPStore.new(conflict_path, ultra_safe: false)
  conflict_p1.trace = conflict_p1_trace
  begin
    conflict_p1.transaction { |transaction| transaction["short_field"] = P1_TABLE["short_field"] }
  rescue BoundaryStop
    nil
  end

  conflict_p2_trace = []
  conflict_p2 = UltraBoundaryPStore.new(conflict_path, ultra_safe: true)
  conflict_p2.trace = conflict_p2_trace
  begin
    conflict_p2.transaction { |transaction| transaction["other_cell"] = P2_TABLE["other_cell"] }
  rescue BoundaryStop
    nil
  end
  conflict_temp = conflict_p2_trace.find { |event| event["phase"] == "ultra_temp_complete_before_rename" }["temp_path"]
  conflict_temp_bytes = File.binread(conflict_temp)
  conflict_loaded = Marshal.load(conflict_temp_bytes)
  combined_table = P1_TABLE.dup
  combined_table["other_cell"] = P2_TABLE["other_cell"]
  combined_bytes = Marshal.dump(combined_table)
  canonical_b_bytes = Marshal.dump(P2_TABLE)

  legal_assertions = {
    "legal_final_formal_matches_E1_A_prefix_O_tail" => legal_formal_bytes == File.binread(File.join(EXHIBITS, "E1-formal-fast-prefix-copy.bin")),
    "legal_temp_matches_E2_B" => legal_temp_bytes == File.binread(File.join(EXHIBITS, "E2-ultra-temp-complete-copy.bin")),
    "legal_P2_did_not_rename" => p2_trace.none? { |event| event.key?("rename_called") && event["rename_called"] }
  }
  conflict_assertions = {
    "P1-then-P2_temp_is_combined_A_plus_B" => conflict_temp_bytes == combined_bytes,
    "P1-then-P2_temp_differs_from_observed_B_alone" => conflict_temp_bytes != canonical_b_bytes,
    "conflict_temp_retains_P1_shortened_field" => conflict_loaded["short_field"] == P1_TABLE["short_field"],
    "conflict_temp_contains_P2_other_cell" => conflict_loaded["other_cell"] == P2_TABLE["other_cell"]
  }

  result = {
    "phase" => "pair-lock-and-byte-provenance",
    "pid" => Process.pid,
    "legal_order_P2_interrupted_then_P1_interrupted_with_lock_release" => {
      "compatible_with_exhibits" => legal_assertions.values.all?,
      "root" => dir,
      "formal_identity" => identity(legal_path),
      "temp_identity" => identity(legal_temp),
      "formal_sha256" => sha256_bytes(legal_formal_bytes),
      "temp_sha256" => sha256_bytes(legal_temp_bytes),
      "assertions" => legal_assertions,
      "explanation" => "P2 writes only its temp and never renames; after its process/lock ends, the untouched O formal can be overwritten by P1's full A prefix without truncate."
    },
    "conflicting_order_P1_first_then_P2_same_path" => {
      "compatible_with_E2_B_alone" => conflict_assertions.values.all? && conflict_temp_bytes == canonical_b_bytes,
      "actual_conflict_temp_sha256" => sha256_bytes(conflict_temp_bytes),
      "observed_E2_B_sha256" => sha256_bytes(canonical_b_bytes),
      "combined_A_plus_B_sha256" => sha256_bytes(combined_bytes),
      "loaded_short_field" => conflict_loaded["short_field"],
      "loaded_other_cell" => conflict_loaded["other_cell"],
      "assertions" => conflict_assertions,
      "conflicting_evidence" => "After P1's prefix-tail state, PStore read-write loading Marshal-loads the complete A prefix and ignores the stale tail; P2 would therefore produce A+B, not B derived from O."
    }
  }
  json_write(File.join(RESULTS, "pair.json"), result)
  puts "pair legal=#{result["legal_order_P2_interrupted_then_P1_interrupted_with_lock_release"]["compatible_with_exhibits"]} conflict_ruled_out=#{!result["conflicting_order_P1_first_then_P2_same_path"]["compatible_with_E2_B_alone"]}"
end

def run_phase(name)
  method_name = "phase_#{name.gsub("-", "_")}"
  send(method_name)
end

def build_all
  FileUtils.rm_rf(OUT)
  prepare_dirs
  phases = %w[baseline p1 p2 ultra-complete control same-init same-write same-skip pair]
  phases.each do |phase|
    log_path = File.join(PHASE_LOGS, "#{phase}.log")
    pid = Process.spawn(RbConfig.ruby, File.expand_path(__FILE__), "phase", phase, out: log_path, err: log_path)
    _, status = Process.wait2(pid)
    unless status.success?
      puts File.read(log_path) if File.exist?(log_path)
      raise "lab phase #{phase} failed with status #{status.inspect}"
    end
    puts "phase #{phase} completed"
  end

  lock_log = File.join(VERIFY, "lock-audit.log")
  lock_pid = Process.spawn(RbConfig.ruby, File.join(HERE, "lock_identity_audit.rb"), out: lock_log, err: lock_log)
  _, lock_status = Process.wait2(lock_pid)
  unless lock_status.success?
    puts File.read(lock_log) if File.exist?(lock_log)
    raise "lock identity audit failed"
  end

  phase_results = Dir.glob(File.join(RESULTS, "*.json")).sort.to_h do |path|
    [File.basename(path, ".json"), JSON.parse(File.read(path))]
  end
  failed_assertion_phases = phase_results.select { |_name, result| result["all_passed"] == false }.keys
  raise "one or more phase assertions failed: #{failed_assertion_phases.join(", ")}" unless failed_assertion_phases.empty?
  lock_audit = JSON.parse(File.read(File.join(VERIFY, "lock-audit.json")))
  raise "lock identity audit failed" unless lock_audit["all_passed"] == true
  pstore_source = File.join(WORKSPACE, "lib", "pstore.rb")
  git_commit = begin
    IO.popen(["git", "-C", WORKSPACE, "rev-parse", "HEAD"], &:read).strip
  rescue StandardError
    nil
  end

  manifest = {
    "case_id" => "GSB1109-PERSONAL-60012",
    "generated_at_utc" => Time.now.utc.iso8601,
    "environment" => { "ruby" => RUBY_VERSION, "platform" => RUBY_PLATFORM, "executable" => RbConfig.ruby },
    "scope_and_safety" => [
      "Self-generated local Marshal samples only.",
      "All writes are confined to #{OUT}.",
      "No alleged original business volume is opened for write, copied back, or replayed."
    ],
    "pstore_source" => { "path" => pstore_source, "sha256" => sha256_file(pstore_source), "git_commit" => git_commit },
    "output_directories" => { "runs" => RUNS, "exhibits" => EXHIBITS, "operation_sheets" => SHEETS, "phase_results" => RESULTS, "verification" => VERIFY },
    "phase_results" => phase_results,
    "lock_identity_audit" => lock_audit,
    "key_conclusions" => {
      "E1_P1_fast_prefix" => "Complete A prefix is present at [0,La), but fast truncate is absent and the whole formal file still has O length/tail; strict PStore fast commit boundary is incomplete. Read-only reopen can parse A because Marshal stops at the complete prefix.",
      "E2_P2_ultra_temp" => "Temp B is complete and parseable at its own inode; formal path still identifies O and no rename occurred. Ultra_safe publication at the formal path has not happened at the frozen boundary.",
      "pair_same_evidence_group" => "A sequential P2-boundary -> process/lock release -> P1-boundary history can produce both exhibits on one path. A same-path P1-first ordering is byte-conflicting because P2 would load A and emit A+B rather than B-alone.",
      "readonly_success_meaning" => "Read-only reopen success proves parseability/byte presence, not truncate, rename, lock release, or a unique occurrence."
    }
  }
  json_write(MANIFEST, manifest)
  puts "manifest=#{MANIFEST}"
  puts "lock_audit_all_passed=#{lock_audit["all_passed"]}"
end

if ARGV[0] == "phase"
  run_phase(ARGV[1])
else
  build_all
end
