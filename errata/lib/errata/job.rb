# frozen_string_literal: true

require "json"
require "digest"

module Errata
  # Drives one hand-off: reads the tape through the same entry point as
  # MARC::Reader (5-byte length slot + raw record), applies the sheet, writes a
  # byte-faithful copy and an audit index keyed by erratum id, original record
  # position and original field occurrence.
  class Job
    AuditEntry = Struct.new(
      :erratum_id, :variant_index, :chosen, :record_index, :record_position,
      :field_tag, :field_occurrence, :subfield_code, :subfield_occurrence,
      :before_utf8, :before_hex, :after_utf8, :after_hex,
      :record_length_before, :record_length_after, keyword_init: true
    )

    def self.run(input_path, manifest_path, output_path, audit_path)
      new(input_path, manifest_path).tap do |job|
        job.apply
        job.write(output_path, audit_path)
      end
    end

    def initialize(input_path, manifest)
      @input_path = input_path
      @manifest = manifest.is_a?(Hash) ? manifest : JSON.parse(File.read(manifest))
      @sheet = build_sheet
      @raw_records, @raw_blobs, @positions = read_tape
      @targets, @anchors = build_targets_and_anchors
    end

    attr_reader :outcome, :audit_entries

    def apply
      patcher = Patcher.new(@sheet, @raw_records, @targets, @anchors)
      @outcome = patcher.run
      build_audit
      @outcome
    end

    def write(output_path, audit_path)
      File.binwrite(output_path, output_bytes)
      File.binwrite(audit_path, JSON.pretty_generate(audit_document) + "\n")
      verify_roundtrip(output_path)
      self
    end

    # The exact bytes the copy must contain. Re-running with an unchanged
    # approved sheet returns the same string (same choices, same bytes).
    def output_bytes
      @raw_blobs.each_with_index.map do |blob, index|
        @outcome.built[index] ? @outcome.built[index].raw : blob
      end.join
    end

    def output_digest
      Digest::SHA256.hexdigest(output_bytes)
    end

    # Re-open the produced copy the normal way: the standard MARC::Reader, plus
    # our own byte-level parser, per local directory.
    def verify_roundtrip(path)
      reread = []
      MARC::Reader.new(path, external_encoding: "UTF-8").each do |record|
        raise Error, "ruby-marc rejected a rebuilt record" unless record.valid?

        reread << record
      end
      raise Error, "record count changed on round trip" unless reread.length == @raw_records.length

      read_raw_tape(path).each do |raw, position|
        record = RawRecord.new(raw)
        raise Error, "length slot mismatch at #{position}" unless record.size == raw.bytesize
      end
      reread
    end

    private

    def build_sheet
      definitions = @manifest.fetch("sheet").map do |id, variants|
        {"id" => id, "variants" => variants}
      end
      PatchSheet.new(definitions)
    end

    # Same record framing as MARC::Reader#each_raw: read the 5-byte record
    # length slot, then the remaining raw bytes. Absolute tape positions are
    # recorded as we go.
    def read_tape
      records = []
      blobs = []
      positions = []
      File.open(@input_path, "rb") do |fh|
        offset = 0
        while (length_s = fh.read(5))
          length = length_s.to_i
          raise MARC::Exception, "invalid record length: #{length_s.inspect}" if length.zero?

          raw = length_s + fh.read(length - 5)
          record = RawRecord.new(raw)
          record.tape_offset = offset
          records << record
          blobs << raw
          positions << offset
          offset += raw.bytesize
        end
      end
      [records, blobs, positions]
    end

    def read_raw_tape(path)
      result = []
      File.open(path, "rb") do |fh|
        offset = 0
        while (length_s = fh.read(5))
          length = length_s.to_i
          raw = length_s + fh.read(length - 5)
          result << [raw, offset]
          offset += raw.bytesize
        end
      end
      result
    end

    def build_targets_and_anchors
      targets = []
      anchors = Hash.new { |h, k| h[k] = {starts: Set.new, ends: Set.new} }

      @manifest.fetch("records").each do |spec|
        record_index = spec.fetch("index")
        record = @raw_records.fetch(record_index)
        pins = spec["pins"] || {}
        (pins["starts"] || []).each { |pos| anchors[record_index][:starts] << pos }
        (pins["ends"] || []).each { |pos| anchors[record_index][:ends] << pos }
        # Records are contiguous on a tape that cannot be re-laid: every edited
        # record keeps its exact length, so every later absolute position holds.
        anchors[record_index][:ends] << record.record_end

        spec.fetch("targets").each do |target_spec|
          field = record.field_at(target_spec.fetch("tag"), target_spec.fetch("field_occurrence", 1))
          location = record.subfield(
            field,
            target_spec.fetch("subfield"),
            target_spec.fetch("subfield_occurrence", 1)
          )
          targets << Target.new(
            record_index,
            target_spec.fetch("erratum"),
            field.tag,
            target_spec.fetch("field_occurrence", 1),
            location.code,
            location.occurrence,
            location
          )
        end
      end
      [targets, anchors]
    end

    def build_audit
      @audit_entries = @targets.map do |target|
        record = @raw_records.fetch(target.record_index)
        rebuilt = @outcome.built.fetch(target.record_index)
        before = target.location.original_bytes(record.raw)
        chosen = @sheet[target.erratum_id].pick(@outcome.choices.fetch(target.erratum_id))
        after = chosen.encode(Encoding::UTF_8).force_encoding(Encoding::BINARY)

        AuditEntry.new(
          erratum_id: target.erratum_id,
          variant_index: @outcome.choices.fetch(target.erratum_id),
          chosen: chosen.encode(Encoding::UTF_8),
          record_index: target.record_index,
          record_position: record.tape_offset,
          field_tag: target.field_tag,
          field_occurrence: target.field_occurrence,
          subfield_code: target.subfield_code,
          subfield_occurrence: target.subfield_occurrence,
          before_utf8: safely_decode(before),
          before_hex: before.unpack1("H*"),
          after_utf8: safely_decode(after),
          after_hex: after.unpack1("H*"),
          record_length_before: record.size,
          record_length_after: rebuilt.size
        )
      end
    end

    def safely_decode(bytes)
      bytes.dup.force_encoding(Encoding::UTF_8).then do |s|
        s.valid_encoding? ? s : bytes.unpack1("H*")
      end
    end

    def audit_document
      {
        "input" => File.basename(@input_path),
        "sha256_output" => output_digest,
        "choices" => @outcome.choices.map { |id, index|
          [id, {"variant_index" => index, "value" => @sheet[id].pick(index)}]
        }.to_h,
        "entries" => @audit_entries.map { |entry| entry.to_h.transform_keys(&:to_s) }
      }
    end
  end
end
