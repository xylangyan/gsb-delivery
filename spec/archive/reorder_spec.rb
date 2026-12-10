# encoding: ascii-8bit
require "spec_helper"
require "msgpack/archive"
require_relative "support"

describe "MessagePack archive ordering", archive: true do
  it "keeps original frame identities when delay order changes output order" do
    Dir.mktmpdir do |dir|
      first = write_volume(dir, "first", [
        { "ts" => 200, "payload" => ext(0x05, [1].pack("n")) },
        { "ts" => 100, "payload" => ext(0x05, [2].pack("n")) }
      ])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.direction = "timestamp-order"
      builder.volume("A", first, {
        "5" => { "material" => "widget", "format" => "count16be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose("timestamp-order")

      expect(result).to be_a(MessagePack::Archive::Deliverable)
      expect(result.frames.map { |frame| [frame.ordinal, frame.original_ordinal] }.sort).to eq([[0, 1], [1, 0]])

      reopened = MessagePack::Archive::FormalRegistry.from(result, manifest)
      expect(reopened.read(result.volumes["A"])).to eq(
        [
          { "ts" => 100, "payload" => 2 },
          { "ts" => 200, "payload" => 1 }
        ]
      )
      inventory = MessagePack::Archive::Publisher.new(manifest, result)
      metadata = reopened.to_h
      expect(metadata["frames"].map { |frame| frame["original_ordinal"] }).to eq([1, 0])
      expect(metadata["manifest"]["direction"]).to eq("timestamp-order")
    end
  end
end
