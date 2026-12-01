# frozen_string_literal: true

# Cabinet relabel acceptance harness.
#
# Reads the faithful intake package (original_pax.tar, retained in the receiving
# system) and, for each candidate output format in the manifest order
# (USTAR then PAX), performs a real Archive::Reader -> Archive::Writer round
# trip into a fresh volume, reopens that volume, and checks every required field
# on every member against the original snapshot. A required field is compared on
# three axes: whether it was registered (is_set?), its whole second, and its
# nanosecond. A volume may be stamped only if a single format preserves every
# required check across the whole package.

$LOAD_PATH.unshift File.expand_path("../lib", __dir__)
require "ffi-libarchive"
require "fileutils"

# This gem release mis-declares archive_entry_*_nsec with a 3-arg setter
# signature, so Entry#mtime_nsec / #atime_nsec raise ArgumentError. Reattach the
# real 1-arg getters under verification-only names; the library itself is left
# untouched.
module Archive
  module C
    attach_function :cab_mtime_nsec, :archive_entry_mtime_nsec, [:pointer], :long
    attach_function :cab_atime_nsec, :archive_entry_atime_nsec, [:pointer], :long
  end
end

BODY = "A".b
ORIGINAL = File.expand_path("original_pax.tar", __dir__)
OUT_DIR = File.expand_path("relabeled", __dir__)

# Manifest, in receiving order. Required fields are the fields the receiving
# sheet demands be verified for each member.
MANIFEST = [
  { name: "m0-zero-sec.bin",         required: [:mtime] },
  { name: "m0-nsec.bin",             required: [:mtime] },
  { name: "atime-undeclared.bin",    required: [:atime] },
  { name: "atime-explicit-zero.bin", required: [:atime] },
].freeze

# Candidate output cabinets in the sheet's format order. PAX uses the full
# interchange format; restricted pax is recorded separately as a diagnostic.
CANDIDATES = [
  { label: "USTAR", format: Archive::FORMAT_TAR_USTAR },
  { label: "PAX",   format: Archive::FORMAT_TAR_PAX_INTERCHANGE },
].freeze

DIAGNOSTIC = { label: "PAX_RESTRICTED", format: Archive::FORMAT_TAR_PAX_RESTRICTED }.freeze

def field_triple(entry, field)
  case field
  when :mtime
    [entry.mtime_is_set?, entry.mtime.to_i, Archive::C.cab_mtime_nsec(entry.entry)]
  when :atime
    [entry.atime_is_set?, entry.atime.to_i, Archive::C.cab_atime_nsec(entry.entry)]
  end
end

def snapshot_original
  snapshot = {}
  Archive.read_open_filename(ORIGINAL) do |reader|
    while (entry = reader.next_header)
      body = reader.read_data
      snapshot[entry.pathname] = {
        mtime: field_triple(entry, :mtime),
        atime: field_triple(entry, :atime),
        body: body,
      }
    end
  end
  snapshot
end

def copy_entry(writer, source)
  writer.new_entry do |target|
    target.pathname = source.pathname
    target.mode = source.mode
    target.filetype = source.filetype
    target.size = source.size

    target.set_mtime(Time.at(source.mtime.to_i), Archive::C.cab_mtime_nsec(source.entry))
    if source.atime_is_set?
      target.set_atime(Time.at(source.atime.to_i), Archive::C.cab_atime_nsec(source.entry))
    else
      target.unset_atime
    end

    writer.write_header(target)
    writer.write_data(BODY)
  end
end

def round_trip(candidate)
  FileUtils.mkdir_p(OUT_DIR)
  output = File.join(OUT_DIR, "#{candidate[:label]}.tar")
  Archive.write_open_filename(output, Archive::COMPRESSION_NONE, candidate[:format]) do |writer|
    Archive.read_open_filename(ORIGINAL) do |reader|
      while (entry = reader.next_header)
        reader.read_data
        copy_entry(writer, entry)
      end
    end
  end
  output
end

def read_back(output)
  result = {}
  Archive.read_open_filename(output) do |reader|
    while (entry = reader.next_header)
      result[entry.pathname] = {
        mtime: field_triple(entry, :mtime),
        atime: field_triple(entry, :atime),
        body: reader.read_data,
      }
    end
  end
  result
end

def check_member(member, original_state, reopened_state)
  rows = []
  member[:required].each do |field|
    expected = original_state[field]
    actual = reopened_state[field]
    rows << {
      field: field,
      expected: expected,
      actual: actual,
      ok: expected == actual,
    }
  end
  body_ok = reopened_state[:body] == original_state[:body]
  [rows, body_ok]
end

def fmt_triple(triple)
  set, sec, nsec = triple
  "set=#{set} sec=#{sec} nsec=#{nsec}"
end

original = snapshot_original
puts "Intake package: #{ORIGINAL}"
puts "Body byte for every member: #{BODY.inspect} (0x#{BODY.ord.to_s(16)})"
puts "Required-field order on the sheet: " \
     "#{MANIFEST.map { |m| "#{m[:name]}->#{m[:required].join('/')}" }.join(' , ')}"
puts

overall = []

(CANDIDATES + [DIAGNOSTIC]).each do |candidate|
  diagnostic = candidate == DIAGNOSTIC
  output = round_trip(candidate)
  reopened = read_back(output)

  puts "===== candidate #{candidate[:label]}#{diagnostic ? ' (diagnostic only)' : ''} ====="
  puts "output volume: #{output}"
  all_ok = true

  MANIFEST.each do |member|
    name = member[:name]
    original_state = original.fetch(name)
    reopened_state = reopened.fetch(name)
    rows, body_ok = check_member(member, original_state, reopened_state)

    puts " member #{name}"
    puts "   original location : #{ORIGINAL}!/#{name}"
    puts "   body byte check   : #{body_ok ? 'PASS' : 'FAIL'} (reopened #{reopened_state[:body].inspect})"
    rows.each do |row|
      all_ok &&= row[:ok]
      status = row[:ok] ? "PASS" : "FAIL"
      puts "   #{row[:field].to_s.ljust(5)} #{status}  expected[#{fmt_triple(row[:expected])}]  actual[#{fmt_triple(row[:actual])}]"
    end
    all_ok &&= body_ok
  end

  verdict = all_ok ? "STAMP-ELIGIBLE" : "REJECTED"
  puts " verdict: #{verdict}"
  puts
  overall << { label: candidate[:label], eligible: all_ok, diagnostic: diagnostic }
end

stampable = overall.reject { |r| r[:diagnostic] }.select { |r| r[:eligible] }
puts "==================== FINAL ===================="
overall.each { |r| puts "#{r[:label]}#{' (diagnostic)' if r[:diagnostic]}: #{r[:eligible] ? 'eligible' : 'not eligible'}" }
if stampable.size == 1
  puts "STAMP: granted, single preserving format = #{stampable.first[:label]}"
else
  puts "STAMP: withheld — no single format preserves every required field across the package"
end
