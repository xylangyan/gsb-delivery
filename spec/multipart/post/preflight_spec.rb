# frozen_string_literal: true

# Released under the MIT License.

require 'multipart/post'
require 'net/http/post/multipart'
require 'support/upload_support'

RSpec.describe Multipart::Post::Preflight do
  def file_entry(name, chunks, length:)
    Multipart::Post::Preflight::Entry.new(
      name,
      Multipart::Post::ChunkSource.new(chunks),
      length: length
    )
  end

  def plan(entries, boundaries:, max_bytes: nil)
    subject = described_class.new(entries, boundaries: boundaries, max_bytes: max_bytes, batch: "B")
    subject.plan!
    subject
  end

  describe "boundary preflight" do
    it "selects c7 for a batch that contains both a7 and b7, only after the file CRLF" do
      first = file_entry("a", ["\r\n--a7", "\r\ntail"], length: 12)
      second = file_entry("b", ["body\r\n--b7"], length: 10)

      batch = plan([first, second], boundaries: %w[a7 b7 c7])
      expect(batch.volumes.size).to eq(1)
      expect(batch.volumes.first.boundary).to eq("c7")
    end

    it "treats the CRLF appended by the library as part of the checked file body" do
      first = file_entry("a", ["xx\r", "\n--a7\r\nzz"], length: 12)
      batch = plan([first], boundaries: %w[a7 b7 c7])
      expect(batch.volumes.first.boundary).to eq("b7")
    end

    it "recognizes a delimiter at the very start of a file body" do
      entry = file_entry("a", ["\r\n--a7", "\r\ntail"], length: 12)
      batch = plan([entry], boundaries: %w[a7 b7 c7])
      expect(batch.volumes.first.boundary).to eq("b7")
    end

    it "recognizes --a7 at the start of a file body followed by CRLF" do
      entry = file_entry("a", ["--a7\r\n", "rest"], length: 10)
      batch = plan([entry], boundaries: %w[a7 b7])
      expect(batch.volumes.first.boundary).to eq("b7")
    end

    it "does not treat a boundary prefix without CRLF or -- as a delimiter" do
      entry = file_entry("a", ["--a7x"], length: 5)
      batch = plan([entry], boundaries: %w[a7 b7 c7])
      expect(batch.volumes.first.boundary).to eq("a7")
    end

    it "refuses to write any volume when no approved boundary works" do
      first = file_entry("a", ["xx\r", "\n--a7\r\nzz"], length: 12)
      second = file_entry("b", ["body\r\n--b7"], length: 10)

      expect do
        plan([first, second], boundaries: %w[a7 b7])
      end.to raise_error(Multipart::Post::Preflight::NoBoundary)
    end

    it "does not emit a partial batch when a later entry has no common boundary" do
      first = file_entry("a", ["plain"], length: 5)
      second = file_entry("b", ["body\r\n--a7\r\n"], length: 12)

      expect do
        plan([first, second], boundaries: %w[a7])
      end.to raise_error(Multipart::Post::Preflight::NoBoundary)
    end

    it "refuses to write any volume when no approved boundary works for the whole batch" do
      first = file_entry("a", ["xx\r", "\n--a7\r\nzz"], length: 12)
      second = file_entry("b", ["body\r\n--b7"], length: 10)

      expect do
        plan([first, second], boundaries: %w[a7 b7])
      end.to raise_error(Multipart::Post::Preflight::NoBoundary)
    end

    it "allows each adjacent volume to use its own boundary when capacity forces a split" do
      first = file_entry("a", ["xx\r", "\n--a7\r\nzz"], length: 12)
      second = file_entry("b", ["body\r\n--b7"], length: 10)

      batch = plan([first, second], boundaries: %w[a7 b7 c7], max_bytes: 200)
      expect(batch.volumes.map(&:boundary)).to eq(%w[b7 a7])
      expect(batch.volumes.map {|volume| volume.entries.map(&:name) }).to eq([["a"], ["b"]])
    end

    it "accepts the normal generated delimiter before the next part" do
      first = file_entry("a", ["tail"], length: 4)
      second = file_entry("b", ["head"], length: 4)
      batch = plan([first, second], boundaries: %w[a7])
      expect(batch.volumes.size).to eq(1)
    end

    it "rejects a field value with a line break or a leading --" do
      expect do
        plan([Multipart::Post::Preflight::Entry.new("x", "a\nb")], boundaries: %w[a7])
      end.to raise_error(Multipart::Post::Preflight::InvalidValue)

      expect do
        plan([Multipart::Post::Preflight::Entry.new("x", "--a7\r\n")], boundaries: %w[a7])
      end.to raise_error(Multipart::Post::Preflight::InvalidValue)
    end

    it "rejects a source whose actual bytes do not match the declared length" do
      entry = file_entry("a", ["abc"], length: 4)
      expect do
        plan([entry], boundaries: %w[a7])
      end.to raise_error(Multipart::Post::Preflight::LengthMismatch)
    end

    it "only terminates a single-read source on nil, not on an empty short read" do
      source = Multipart::Post::ChunkSource.new(["ab", "", "cd"])
      entry = Multipart::Post::Preflight::Entry.new("a", source, length: 4)
      batch = plan([entry], boundaries: %w[a7])

      body = batch.volumes.first.body
      expect(body).to include("abcd")
    end
  end

  describe "volume splitting" do
    it "keeps a whole batch in one volume when there is no capacity limit" do
      entries = [
        file_entry("a", ["hello"], length: 5),
        Multipart::Post::Preflight::Entry.new("note", "text")
      ]

      batch = plan(entries, boundaries: %w[a7])
      expect(batch.volumes.size).to eq(1)
    end

    it "uses the fewest adjacent volumes, then the smallest total bytes" do
      entries = [
        file_entry("a", ["hello"], length: 5),
        Multipart::Post::Preflight::Entry.new("note", "text")
      ]

      # 200 fits volume [a] (186) and [note] (67); both [a, note] is 253.
      batch = plan(entries, boundaries: %w[a7], max_bytes: 200)
      expect(batch.volumes.size).to eq(2)
      expect(batch.volumes.map {|volume| volume.entries.map(&:name) }).to eq([["a"], ["note"]])
      expect(batch.volumes.map(&:content_length)).to eq([186, 67])
    end

    it "preserves original entry order across adjacent volumes" do
      entries = [
        file_entry("a", ["a"], length: 1),
        Multipart::Post::Preflight::Entry.new("note", "n"),
        file_entry("b", ["b"], length: 1)
      ]

      batch = plan(entries, boundaries: %w[a7], max_bytes: 200)
      expect(batch.volumes.map {|volume| volume.entries.map(&:name) }).to eq(
        [["a"], ["note"], ["b"]]
      )
    end

    it "raises a specific capacity error when a single entry cannot fit" do
      entry = file_entry("a", ["hello"], length: 5)
      expect do
        plan([entry], boundaries: %w[a7], max_bytes: 100)
      end.to raise_error(Multipart::Post::Preflight::CapacityExceeded)
    end

    it "chooses the earliest approved boundary for equal length" do
      entries = [Multipart::Post::Preflight::Entry.new("note", "text")]
      batch = plan(entries, boundaries: %w[a7 b7 c7], max_bytes: 100)
      expect(batch.volumes.first.boundary).to eq("a7")
    end

    it "plans the fewest exact volumes when a c7-conflicting entry forces a split" do
      first = file_entry("a", ["\r\n--a7\r\nrest"], length: 12)
      second = file_entry("b", ["body\r\n--b7"], length: 10)
      third = file_entry("c", ["mid\r\n--c7\r\nrest"], length: 15)

      # Each entry cannot use one of a7/b7/c7.  With 300 bytes per volume the
      # shortest legal plan is three adjacent volumes: [a], [b], [c].
      batch = plan([first, second, third], boundaries: %w[a7 b7 c7], max_bytes: 300)

      expect(batch.volumes.size).to eq(3)
      expect(batch.volumes.map(&:boundary)).to eq(%w[b7 a7 a7])
      expect(batch.volumes.map {|volume| volume.entries.map(&:name) }).to eq(
        [["a"], ["b"], ["c"]]
      )

      batch.volumes.each do |volume|
        expect(volume.content_length).to eq(volume.body.bytesize)

        parts = Multipart::Post::Parser.parse(volume.body, volume.boundary)
        expect(parts.map(&:name)).to eq(volume.entries.map(&:name))
        expect(parts.map(&:body)).to eq(
          volume.entries.map do |entry|
            entry.spool.rewind
            entry.spool.read.b
          end
        )
      end
    end
  end

  describe "wire output" do
    it "writes a real multipart body whose Content-Length matches its actual bytes" do
      entries = [
        file_entry("file", ["hello ", "world"], length: 11),
        Multipart::Post::Preflight::Entry.new("note", "payload")
      ]

      batch = plan(entries, boundaries: %w[a7])

      batch.volumes.each do |volume|
        expect(volume.content_type).to eq("multipart/form-data; boundary=#{volume.boundary}")
        expect(volume.content_length).to eq(volume.body.b.bytesize)

        parts = Multipart::Post::Parser.parse(volume.body, volume.boundary)
        expect(parts.map(&:name)).to eq(%w[file note])
        expect(parts[0].body).to eq("hello world")
        expect(parts[0].content_length).to eq(11)
        expect(parts[1].body).to eq("payload")
      end
    end

    it "keeps duplicate field names and their original order" do
      entries = [
        Multipart::Post::Preflight::Entry.new("attachment", "first"),
        Multipart::Post::Preflight::Entry.new("note", "between"),
        Multipart::Post::Preflight::Entry.new("attachment", "second")
      ]

      batch = plan(entries, boundaries: %w[a7])
      parts = Multipart::Post::Parser.parse(batch.volumes.first.body, "a7")
      expect(parts.map(&:name)).to eq(%w[attachment note attachment])
      expect(parts.map(&:body)).to eq(%w[first between second])
    end
  end

  describe "legacy path" do
    it "still builds the existing fixed-boundary request without preflight" do
      request = Net::HTTP::Post::Multipart.new(
        "/upload",
        {"note" => "ok", "file" => Multipart::Post::UploadIO.new(StringIO.new("abc"), "text/plain", "a.txt")},
        {},
        "fixed"
      )

      expect(request.boundary).to eq("fixed")
      expect(request["content-type"]).to eq("multipart/form-data; boundary=fixed")
      expect(request.content_length).to eq(request.body_stream.read.bytesize)
    end
  end
end
