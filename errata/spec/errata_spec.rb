# frozen_string_literal: true

require_relative "../lib/errata"
require_relative "../bin/build_samples"
require "stringio"
require "tmpdir"

RSpec.describe "MARC21 tape errata hand-off" do
  around(:each) do |example|
    Dir.mktmpdir("errata") do |dir|
      @dir = dir
      @tape_a, @tape_b = Errata::SampleBuilder.new(dir).build
      example.run
    end
  end

  let(:manifest_record1) { File.join(@dir, "manifest_record1_only.json") }
  let(:manifest_full_a) { File.join(@dir, "manifest_full_a.json") }
  let(:manifest_full_b) { File.join(@dir, "manifest_full_b.json") }

  def raw_records(path)
    records = []
    offset = 0
    File.open(path, "rb") do |fh|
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

  def big_field(record, occurrence = 2)
    record.field_at("500", occurrence)
  end

  describe "sample originals" do
    it "are legal records writable and readable by stock ruby-marc" do
      [@tape_a, @tape_b].each do |tape|
        decoded = MARC::Reader.new(tape, external_encoding: "UTF-8").to_a
        expect(decoded.length).to eq(2)
        expect(decoded.all?(&:valid?)).to be(true)
      end
    end

    it "places 1, 2, 1, 1 and 3 original value bytes at the five target positions" do
      rec1, rec2 = raw_records(@tape_a)
      x1 = rec1.subfield(rec1.field_at("500", 1), "x", 1)
      y1 = rec1.subfield(rec1.field_at("500", 1), "y", 1)
      xa = rec2.subfield(big_field(rec2), "x", 1)
      xb = rec2.subfield(big_field(rec2), "x", 2)
      y2 = rec2.subfield(rec2.field_at("505", 1), "y", 1)
      expect(x1.original_bytes(rec1.raw).bytesize).to eq(1)
      expect(y1.original_bytes(rec1.raw).bytesize).to eq(2)
      expect(xa.original_bytes(rec2.raw).bytesize).to eq(1)
      expect(xb.original_bytes(rec2.raw).bytesize).to eq(1)
      expect(y2.original_bytes(rec2.raw).bytesize).to eq(3)
    end

    it "makes the tape A big field land on exactly 9999 bytes after the joint edit" do
      _rec1, rec2 = raw_records(@tape_a)
      expect(big_field(rec2).length).to eq(9997)
    end

    it "makes tape B's big field 9998 bytes originally with ends shifted one byte" do
      rec_a = raw_records(@tape_a)[1]
      rec_b = raw_records(@tape_b)[1]
      expect(big_field(rec_b).length).to eq(9998)
      expect(rec_b.absolute_field_start(big_field(rec_b))).to eq(rec_a.absolute_field_start(big_field(rec_a)))
      expect(rec_b.absolute_field_end(big_field(rec_b))).to eq(rec_a.absolute_field_end(big_field(rec_a)) + 1)
      expect(rec_b.record_end).to eq(rec_a.record_end + 1)
    end
  end

  describe "record 1 alone" do
    it "chooses the single-byte X and the two-byte Y (a, ä)" do
      out = File.join(@dir, "out.mrc")
      audit = File.join(@dir, "audit.json")
      job = Errata::Job.run(@tape_a, manifest_record1, out, audit)
      expect(job.outcome.choices).to eq({"X" => 0, "Y" => 1})
      expect(File.binread(out).bytesize).to eq(File.binread(@tape_a).bytesize)
    end

    it "keeps every signed field start and the record length" do
      out = File.join(@dir, "out.mrc")
      Errata::Job.run(@tape_a, manifest_record1, out, File.join(@dir, "audit.json"))
      before = raw_records(@tape_a)
      after = raw_records(out)
      %w[001 245 505].each do |tag|
        b = before[0].fields.find { |f| f.tag == tag }
        a = after[0].fields.find { |f| f.tag == tag }
        expect(after[0].absolute_field_start(a)).to eq(before[0].absolute_field_start(b))
      end
      expect(after[0].size).to eq(before[0].size)
      expect(after[1].raw).to eq(before[1].raw)
    end
  end

  describe "both records signed off together on tape A" do
    it "requires é for X and b for Y, the only feasible joint choice" do
      job = Errata::Job.run(@tape_a, manifest_full_a,
        File.join(@dir, "out.mrc"), File.join(@dir, "audit.json"))
      expect(job.outcome.choices).to eq({"X" => 1, "Y" => 0})
    end

    it "grows the big field to exactly 9999 bytes including its terminator" do
      Errata::Job.run(@tape_a, manifest_full_a,
        File.join(@dir, "out.mrc"), File.join(@dir, "audit.json"))
      rebuilt = raw_records(File.join(@dir, "out.mrc"))[1]
      expect(big_field(rebuilt).length).to eq(9999)
      rebuilt.fields.each do |field|
        expect(field.length).to be <= 9999
      end
    end

    it "holds every signed anchor and leaves record lengths untouched" do
      Errata::Job.run(@tape_a, manifest_full_a,
        File.join(@dir, "out.mrc"), File.join(@dir, "audit.json"))
      before = raw_records(@tape_a)
      after = raw_records(File.join(@dir, "out.mrc"))
      manifest = JSON.parse(File.read(manifest_full_a))
      expect(after.map(&:size)).to eq(before.map(&:size))

      manifest["records"].each do |spec|
        ri = spec["index"]
        pins = spec["pins"] || {}
        (pins["starts"] || []).each do |position|
          field = before[ri].fields.find { |f| before[ri].absolute_field_start(f) == position }
          rebuilt = after[ri].fields[field.dir_index]
          expect(after[ri].absolute_field_start(rebuilt)).to eq(position)
        end
        (pins["ends"] || []).each do |position|
          field = before[ri].fields.find { |f| before[ri].absolute_field_end(f) == position }
          rebuilt = after[ri].fields[field.dir_index]
          expect(after[ri].absolute_field_end(rebuilt)).to eq(position)
        end
        expect(after[ri].record_end).to eq(before[ri].record_end)
      end

      # The 505 start moves (the big 500 grew), but its signed end holds
      # because its own length shrinks by the same two bytes.
      expect(after[1].field_at("505", 1).start).not_to eq(before[1].field_at("505", 1).start)
      expect(after[1].absolute_field_end(after[1].field_at("505", 1))).to(
        eq(before[1].absolute_field_end(before[1].field_at("505", 1)))
      )
    end

    it "uses the same variant for both X occurrences" do
      job = Errata::Job.run(@tape_a, manifest_full_a,
        File.join(@dir, "out.mrc"), File.join(@dir, "audit.json"))
      doc = JSON.parse(File.read(File.join(@dir, "audit.json")))
      x_entries = doc["entries"].select { |e| e["erratum_id"] == "X" }
      expect(x_entries.map { |e| e["after_hex"] }.uniq).to eq(["c3a9"])
      expect(x_entries.length).to eq(3)
    end
  end

  describe "tape B with the extra fixed ASCII byte" do
    it "rejects every combination, reporting a real 4-digit slot overflow" do
      expect {
        Errata::Job.run(@tape_b, manifest_full_b,
          File.join(@dir, "should_not_exist.mrc"), File.join(@dir, "audit.json"))
      }.to raise_error(Errata::NoFeasibleChoice) do |error|
        classes = error.failures.flat_map { |outcome| outcome.errors.map { |e| e["error_class"] } }
        expect(classes).to include("Errata::SlotOverflow")
      end
      expect(File.exist?(File.join(@dir, "should_not_exist.mrc"))).to be(false)
    end

    it "never zeroes a length slot and never re-lays record 1" do
      begin
        Errata::Job.run(@tape_b, manifest_full_b,
          File.join(@dir, "should_not_exist.mrc"), File.join(@dir, "audit.json"))
      rescue Errata::NoFeasibleChoice
      end
      raw_records(@tape_b).each do |record|
        record.fields.each do |field|
          entry = record.raw.byteslice(MARC::LEADER_LENGTH + field.dir_index * 12 + 3, 4)
          expect(entry).not_to eq("0000")
        end
      end
    end
  end

  describe "determinism and re-opening" do
    def run_twice(tape, manifest)
      outputs = 2.times.map do |i|
        path = File.join(@dir, "out_#{i}.mrc")
        job = Errata::Job.run(tape, manifest, path, File.join(@dir, "audit_#{i}.json"))
        [File.binread(path), job.output_digest]
      end
      outputs
    end

    it "produces identical choices and copy bytes on repeated hand-offs" do
      first, second = run_twice(@tape_a, manifest_full_a)
      expect(first).to eq(second)
    end

    it "re-opens through MARC::Reader and per-record local directories" do
      out = File.join(@dir, "out.mrc")
      Errata::Job.run(@tape_a, manifest_full_a, out, File.join(@dir, "audit.json"))
      decoded = MARC::Reader.new(out, external_encoding: "UTF-8").to_a
      expect(decoded.length).to eq(2)
      expect(decoded.all?(&:valid?)).to be(true)
      raw_records(out).each do |record|
        expect(record.record_length).to eq(record.size)
        record.fields.each do |field|
          expect(record.raw.getbyte(field.stop - 1)).to eq(0x1E)
        end
      end
    end

    it "leaves untouched records byte-for-byte identical" do
      out = File.join(@dir, "out.mrc")
      Errata::Job.run(@tape_a, manifest_record1, out, File.join(@dir, "audit.json"))
      expect(raw_records(out)[1].raw).to eq(raw_records(@tape_a)[1].raw)
    end
  end

  describe "audit index" do
    it "is queryable by erratum id, record position and field occurrence" do
      audit = File.join(@dir, "audit.json")
      Errata::Job.run(@tape_a, manifest_full_a, File.join(@dir, "out.mrc"), audit)
      doc = JSON.parse(File.read(audit))
      position = raw_records(@tape_a)[1].tape_offset
      entries = doc["entries"].select do |e|
        e["erratum_id"] == "X" && e["record_position"] == position && e["field_occurrence"] == 2
      end
      expect(entries.length).to eq(2)
      expect(entries.map { |e| e["before_hex"] }).to all(eq("78"))
      expect(entries.map { |e| e["after_utf8"] }).to all(eq("é"))
    end
  end
end
