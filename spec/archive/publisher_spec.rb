# encoding: ascii-8bit
require "spec_helper"
require "msgpack/archive"

describe MessagePack::Archive::Publisher, archive: true do
  it "publishes a release that can be reopened through the formal registry alone" do
    Dir.mktmpdir do |dir|
      input = File.join(dir, "input")
      FileUtils.mkdir_p(input)
      volume = write_volume(input, "one", [
        { "ts" => 1, "payload" => ext(0x05, [10].pack("n")) },
        ext(0x06, "opaque-tag")
      ])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.material("vendor", retention: true)
      builder.volume("A", volume, {
        "0x05" => { "material" => "widget", "format" => "count16be" },
        "0x06" => { "material" => "vendor", "label" => "legacy-brand" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(input, builder))
      deliverable = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(deliverable).to be_a(MessagePack::Archive::Deliverable)

      output = File.join(dir, "output")
      release = MessagePack::Archive::Publisher.new(manifest, deliverable).publish(output)
      release_dir = File.join(output, release)

      metadata = JSON.parse(File.binread(File.join(release_dir, "registry.json")))
      expect(metadata["materials"].map { |entry| entry["material"] }).to eq(["widget"])
      retained = metadata["retained"].first
      expect(retained["original_type"]).to eq(0x06)
      expect(retained["original_label"]).to eq("legacy-brand")
      sidecar = File.binread(File.join(release_dir, retained["original_payload_file"]))
      expect(sidecar).to eq("opaque-tag")

      reader = MessagePack::Archive::ReleaseReader.new(release_dir, manifest)
      expect(reader.read_volumes.map(&:value)).to eq(
        [
          { "ts" => 1, "payload" => 10 },
          MessagePack::ExtensionValue.new(0x06, "opaque-tag")
        ]
      )
      inventory = reader.metadata["frames"]
      expect(inventory.map { |entry| entry["original_ordinal"] }).to eq([0, 1])
      expect(inventory.map { |entry| entry["changed"] }).to eq([true, false])

      latest = JSON.parse(File.binread(File.join(output, "latest.json")))
      expect(latest["release"]).to eq(release)
      expect(latest["volumes"]).to eq(
        "A" => Digest::SHA256.hexdigest(deliverable.volumes["A"])
      )
    end
  end

  it "writes a conflict report without disturbing an existing release" do
    Dir.mktmpdir do |dir|
      input = File.join(dir, "input")
      FileUtils.mkdir_p(input)
      volume = write_volume(input, "one", [ext(0x05, [70_000].pack("N"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", volume, {
        "0x05" => { "material" => "widget", "format" => "count32be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(input, builder))
      report = MessagePack::Archive::Consolidator.new(manifest).choose
      expect(report).to be_a(MessagePack::Archive::ConflictReport)

      output = File.join(dir, "output")
      previous = File.join(output, "previous-release")
      FileUtils.mkdir_p(previous)
      File.binwrite(File.join(previous, "marker"), "untouched")

      report_path = MessagePack::Archive::Publisher.write_conflict(output, manifest, report)
      written = JSON.parse(File.binread(report_path))
      expect(written["status"]).to eq("conflict")
      expect(written["conflicts"].first["kind"]).to eq("field_range")
      expect(File.binread(File.join(previous, "marker"))).to eq("untouched")
      expect(Dir.children(output).sort).to eq(%w[previous-release reports])
    end
  end
end
