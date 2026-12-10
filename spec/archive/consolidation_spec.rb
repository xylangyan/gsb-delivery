# encoding: ascii-8bit
require "spec_helper"
require "msgpack/archive"
require_relative "support"

describe "MessagePack archive consolidation", archive: true do
  def builder_with(two_formats: true, retention: false, formats: nil)
    builder = MessagePack::Archive::ManifestBuilder.new
    builder.material(
      "widget",
      allowed_types: [0x21, 0x24],
      allowed_formats: two_formats ? %w[count16be count32be] : %w[count16be],
      description: "counted widget"
    )

    builder.material("vendor", retention: true) if retention
    builder
  end

  it "uses one formal type per material and rewrites every old registration" do
    Dir.mktmpdir do |dir|
      first = write_volume(dir, "first", [
        { "ts" => 10, "payload" => ext(0x05, [7].pack("n")) },
        { "ts" => 20, "payload" => ext(0x06, [9].pack("N")) },
        ext(0x05, [11].pack("n"))
      ])
      second = write_volume(dir, "second", [
        ext(0x09, [12].pack("n")),
        { "payload" => ext(0x06, [13].pack("N")) }
      ])

      builder = builder_with
      builder.volume("A", first, {
        "0x05" => { "material" => "widget", "format" => "count16be" },
        "0x06" => { "material" => "widget", "format" => "count32be" }
      })
      builder.volume("B", second, {
        "0x09" => { "material" => "widget", "format" => "count16be" },
        "0x06" => { "material" => "widget", "format" => "count32be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose

      expect(result).to be_a(MessagePack::Archive::Deliverable)
      expect(result.registry["widget"][:type]).to eq(0x21)
      expect(result.registry["widget"][:format]).to eq("count16be")

      reopened = MessagePack::Archive::FormalRegistry.from(result, manifest)
      values = reopened.read(result.volumes["A"])
      expect(values).to eq(
        [
          { "ts" => 10, "payload" => 7 },
          { "ts" => 20, "payload" => 9 },
          11
        ]
      )
      expect(reopened.read(result.volumes["B"])).to eq([12, { "payload" => 13 }])
    end
  end

  it "never registers the same target type to two materials" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x05, [1].pack("n")), ext(0x09, [1].pack("n"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("a", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.material("b", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", path, {
        "0x05" => { "material" => "a", "format" => "count16be" },
        "0x09" => { "material" => "b", "format" => "count16be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose

      expect(result).to be_a(MessagePack::Archive::ConflictReport)
      expect(result.conflicts.map { |conflict| conflict["kind"] }).to include("signoff")
      expect(result.conflicts.map { |conflict| conflict["target_type"] }).to include(0x21)
    end
  end

  it "keeps a retained source's original type and payload, and records both" do
    Dir.mktmpdir do |dir|
      first = write_volume(dir, "first", [
        { "ts" => 100, "payload" => ext(0x05, [42].pack("n")) },
        { "ts" => 200, "note" => ext(0x06, "vendor-x") }
      ])
      builder = builder_with(retention: true)
      builder.volume("A", first, {
        "0x05" => { "material" => "widget", "format" => "count16be" },
        "0x06" => { "material" => "vendor", "label" => "old-tag" }
      }, frozen: { 1 => [3] })

      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(result).to be_a(MessagePack::Archive::Deliverable)

      registry = MessagePack::Archive::FormalRegistry.from(result, manifest)
      expect(registry.read(result.volumes["A"])).to eq(
        [
          { "ts" => 100, "payload" => 42 },
          { "ts" => 200, "note" => MessagePack::ExtensionValue.new(0x06, "vendor-x") }
        ]
      )

      record = registry.to_h["retained"].first
      expect(record["original_type"]).to eq(0x06)
      expect(record["original_label"]).to eq("old-tag")
      expect(record["original_payload_sha256"]).to eq(Digest::SHA256.hexdigest("vendor-x"))

      original_frame = load_frames(first)[1]
      expect(ext_nodes(original_frame).first[1].payload).to eq("vendor-x")
    end
  end

  it "forbids a formal target from claiming a retained source's type" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x06, "vendor-x")])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x06], allowed_formats: %w[count16be])
      builder.material("vendor", retention: true)
      builder.volume("A", path, {
        "0x06" => { "material" => "vendor", "label" => "old" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(result).to be_a(MessagePack::Archive::ConflictReport)
      expect(result.conflicts.map { |conflict| conflict["target_type"] }).to include(0x06)
      expect(result.conflicts.first["message"]).to match(/reserved/)
    end
  end

  it "reports a value that the signed narrow format cannot hold" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x05, [70_000].pack("N"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", path, {
        "0x05" => { "material" => "widget", "format" => "count32be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(result).to be_a(MessagePack::Archive::ConflictReport)
      conflict = result.conflicts.first
      expect(conflict["kind"]).to eq("field_range")
      expect(conflict["value"]).to eq(70_000)
      expect(conflict["volume"]).to eq("A")
      expect(conflict["frame"]).to eq(0)
      expect(conflict["maximum"]).to eq(65_535)
    end
  end

  it "prefers the candidate that actually changes the fewest source frames" do
    Dir.mktmpdir do |dir|
      first = write_volume(dir, "first", [
        ext(0x21, [1].pack("n")),
        ext(0x22, [2].pack("n"))
      ])

      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21, 0x22], allowed_formats: %w[count16be])
      builder.volume("A", first, {
        "0x21" => { "material" => "widget", "format" => "count16be" },
        "0x22" => { "material" => "widget", "format" => "count16be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose

      expect(result).to be_a(MessagePack::Archive::Deliverable)
      expect(result.changed_frames).to eq(1)
      second_frame = load_frames(first).last
      expect(result.changed.first[:original_sha256]).to eq(Digest::SHA256.hexdigest(second_frame.bytes))
      expect(result.changed.first[:frame]).to eq(1)
      expect(result.registry["widget"][:type]).to eq(0x21)
    end
  end

  it "refuses to change a frame path signed as frozen" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x05, [1].pack("n"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", path, {
        "0x05" => { "material" => "widget", "format" => "count16be" }
      }, frozen: { 0 => [] })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(result).to be_a(MessagePack::Archive::ConflictReport)
      expect(result.conflicts.first["kind"]).to eq("frozen")
      expect(result.conflicts.first["path"]).to eq([])
    end
  end

  it "reports a volume that cannot fit the chosen wide format" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x05, [1].pack("n"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count32be])
      builder.volume("A", path, {
        "0x05" => { "material" => "widget", "format" => "count16be" }
      }, capacity_bytes: 4)
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(result).to be_a(MessagePack::Archive::ConflictReport)
      conflict = result.conflicts.first
      expect(conflict["kind"]).to eq("capacity")
      expect(conflict["volume"]).to eq("A")
      expect(conflict["bytes"]).to eq(6)
      expect(conflict["capacity_bytes"]).to eq(4)
      expect(conflict["changed_frames"]).to eq([0])
    end
  end

  it "detects a source type that means different materials in different volumes" do
    Dir.mktmpdir do |dir|
      first = write_volume(dir, "first", [ext(0x07, [1].pack("n"))])
      second = write_volume(dir, "second", [ext(0x07, [2].pack("n"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("a", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.material("b", allowed_types: [0x22], allowed_formats: %w[count16be])
      builder.volume("A", first, { "7" => { "material" => "a", "format" => "count16be" } })
      builder.volume("B", second, { "7" => { "material" => "b", "format" => "count16be" } })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose

      expect(result).to be_a(MessagePack::Archive::Deliverable)
      expect(result.registry["a"][:type]).to eq(0x21)
      expect(result.registry["b"][:type]).to eq(0x22)
      reopened = MessagePack::Archive::FormalRegistry.from(result, manifest)
      expect(reopened.read(result.volumes["A"])).to eq(1)
      expect(reopened.read(result.volumes["B"])).to eq(2)
    end
  end

  it "keeps exactly one target payload format for every formal material" do
    Dir.mktmpdir do |dir|
      first = write_volume(dir, "first", [ext(0x05, [1].pack("n"))])
      second = write_volume(dir, "second", [ext(0x05, [2].pack("N"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be count32be])
      builder.volume("A", first, { "5" => { "material" => "widget", "format" => "count16be" } })
      builder.volume("B", second, { "5" => { "material" => "widget", "format" => "count32be" } })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose

      expect(result).to be_a(MessagePack::Archive::Deliverable)
      expect(result.registry["widget"][:format]).to eq("count16be")
      payloads = result.volumes.values.flat_map do |bytes|
        MessagePack::Archive::FrameReader.scan(bytes).flat_map do |frame|
          ext_nodes(frame).map { |_path, node| node.payload.bytesize }
        end
      end
      expect(payloads).to eq([2, 2])
    end
  end

  it "detects a tampered frame boundary or sign-off before planning" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x05, [1].pack("n"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", path, {
        "0x05" => { "material" => "widget", "format" => "count16be" }
      })
      manifest_path = signed_manifest(dir, builder)
      document = JSON.parse(File.binread(manifest_path))
      document["volumes"][0]["frames"][0]["length"] = 3
      File.binwrite(manifest_path, JSON.generate(document))

      expect do
        MessagePack::Archive::Manifest.load(manifest_path)
      end.to raise_error(MessagePack::Archive::ManifestError, /sign-off|signed frame digest/)
    end
  end
end
