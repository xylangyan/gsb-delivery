# frozen_string_literal: true

# Builds the two sample tapes described in the hand-off.
#
# Both tapes are written by the stock MARC::Writer, so every original record is
# a legal ISO 2709 record that re-opens through MARC::Reader.
#
# Erratum sheet (priority order, single-byte variants listed first):
#   X -> ["a", "é"]   (1 byte / 2 bytes in UTF-8)
#   Y -> ["b", "ä"]   (1 byte / 2 bytes in UTF-8)
#
# Tape A:
#   record 1 - two editable subfields (X = 1 original byte, Y = 2 original
#              bytes), pinned fields before and after; every feasible choice
#              totals 3 value bytes.
#   record 2 - big 500 (occurrence 2) holding two X values of 1 byte each,
#              whose post-errata length including its terminator is exactly
#              9999; following 505 holds one 3-byte Y value.
# Tape B:
#   one extra fixed ASCII byte inside the big 500 (9998 bytes originally,
#   still legal), with the signed range end and record end shifted one byte.
require "marc"
require "json"
require "fileutils"

require_relative "../lib/errata"

module Errata
  class SampleBuilder
    SHEET = {"X" => ["a", "é"], "Y" => ["b", "ä"]}.freeze

    def initialize(dir)
      @dir = dir
      FileUtils.mkdir_p(dir)
    end

    def build
      tape_a = File.join(@dir, "tape_a.mrc")
      tape_b = File.join(@dir, "tape_b.mrc")
      write_tape(tape_a, extra_byte: false)
      write_tape(tape_b, extra_byte: true)
      write_manifests(tape_a, tape_b)
      [tape_a, tape_b]
    end

    private

    def write_tape(path, extra_byte:)
      MARC::Writer.new(path) do |writer|
        writer.write(record_one)
        writer.write(record_two(extra_byte))
      end
    end

    def record_one
      record = MARC::Record.new
      record << MARC::ControlField.new("001", "rec-one-0001")
      record << MARC::DataField.new("245", "1", "0", ["a", "Signed off title"])
      # X originally occupies 1 value byte, Y 2 value bytes (not approved
      # spellings); feasible replacements must total 3 bytes overall.
      record << MARC::DataField.new("500", " ", " ", ["x", "x"], ["y", "ü"])
      record << MARC::DataField.new("505", "0", " ", ["a", "Signed off trailer"])
      record
    end

    def record_two(extra_byte)
      record = MARC::Record.new
      record << MARC::ControlField.new("001", "rec-two-0002")
      record << MARC::DataField.new("500", " ", " ", ["a", "small fixed note"])

      # Big field: two 1-byte X values plus fixed ASCII filler. With the joint
      # solution (é, é) each X gains one byte, so the original must be
      # 9997 bytes to land on exactly 9999 including the terminator.
      target_post_edit = 9999
      x_growth = 2 # two X values, each growing by one byte under é
      wanted_original = target_post_edit - x_growth + (extra_byte ? 1 : 0)
      fixed = fixed_filler(wanted_original)
      record << MARC::DataField.new("500", " ", " ", ["x", "x"], ["x", "x"], ["a", fixed])

      # Y originally occupies 3 value bytes; the joint choice "b" shrinks it by
      # exactly the two bytes the big field grows, keeping every signed anchor.
      record << MARC::DataField.new("505", " ", " ", ["y", "中"])
      record
    end

    # Size the ASCII filler so the whole 500 field including terminator equals
    # wanted_original bytes.
    def fixed_filler(wanted_field_length)
      overhead = 2 # indicators
      overhead += 2 * (1 + 1 + 1) # two $x subfields: delimiter, code, 1-byte value
      overhead += 1 + 1 # $a delimiter and code
      overhead += 1 # END_OF_FIELD
      filler_length = wanted_field_length - overhead
      raise "filler would be negative" if filler_length.negative?

      "A" * filler_length
    end

    def write_manifests(tape_a, tape_b)
      full_a = {
        "sheet" => SHEET,
        "records" => [
          {
            "index" => 0,
            "pins" => {"starts" => pinned_starts(tape_a, 0, %w[001 245 505])},
            "targets" => [
              {"erratum" => "X", "tag" => "500", "field_occurrence" => 1,
               "subfield" => "x", "subfield_occurrence" => 1},
              {"erratum" => "Y", "tag" => "500", "field_occurrence" => 1,
               "subfield" => "y", "subfield_occurrence" => 1}
            ]
          },
          {
            "index" => 1,
            "pins" => {"starts" => pinned_starts(tape_a, 1, %w[001 500]),
                       "ends" => signed_ends(tape_a, 1)},
            "targets" => [
              {"erratum" => "X", "tag" => "500", "field_occurrence" => 2,
               "subfield" => "x", "subfield_occurrence" => 1},
              {"erratum" => "X", "tag" => "500", "field_occurrence" => 2,
               "subfield" => "x", "subfield_occurrence" => 2},
              {"erratum" => "Y", "tag" => "505", "field_occurrence" => 1,
               "subfield" => "y", "subfield_occurrence" => 1}
            ]
          }
        ]
      }

      File.binwrite(File.join(@dir, "manifest_full_a.json"), JSON.pretty_generate(full_a) + "\n")

      only_one = Marshal.load(Marshal.dump(full_a))
      only_one["records"] = only_one["records"].slice(0, 1)
      File.binwrite(File.join(@dir, "manifest_record1_only.json"),
        JSON.pretty_generate(only_one) + "\n")

      full_b = Marshal.load(Marshal.dump(full_a))
      full_b["records"][1]["pins"] = {
        "starts" => pinned_starts(tape_b, 1, %w[001 500]),
        "ends" => signed_ends(tape_b, 1)
      }
      File.binwrite(File.join(@dir, "manifest_full_b.json"), JSON.pretty_generate(full_b) + "\n")
    end

    # Absolute start positions of the given tags, via the byte-level parser.
    def pinned_starts(tape, record_index, tags)
      record = read_records(tape)[record_index]
      tags.map do |tag|
        record.fields.select { |f| f.tag == tag }.map { |f| record.absolute_field_start(f) }
      end.flatten.sort
    end

    # Signed range end = last byte of the final field of the record; the record
    # end itself is pinned automatically by Job.
    def signed_ends(tape, record_index)
      record = read_records(tape)[record_index]
      [record.absolute_field_end(record.fields.last)]
    end

    def read_records(tape)
      records = []
      offset = 0
      File.open(tape, "rb") do |fh|
        while (length_s = fh.read(5))
          raw = length_s + fh.read(length_s.to_i - 5)
          record = Errata::RawRecord.new(raw)
          record.tape_offset = offset
          records << record
          offset += raw.bytesize
        end
      end
      records
    end
  end
end

if $PROGRAM_NAME == __FILE__
  target = ARGV.fetch(0, File.join(__dir__, "..", "out", "samples"))
  paths = Errata::SampleBuilder.new(File.expand_path(target)).build
  puts paths
end
