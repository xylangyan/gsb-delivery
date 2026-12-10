# encoding: ascii-8bit
require "spec_helper"
require "msgpack/archive"
require_relative "support"

describe MessagePack::Archive::FormalRegistry, archive: true do
  it "reads registered payloads without hijacking ordinary Integer packing" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [
        ext(0x05, [7].pack("n")),
        { "plain" => 3, "text" => "ok" }
      ])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", path, {
        "0x05" => { "material" => "widget", "format" => "count16be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      registry = MessagePack::Archive::FormalRegistry.from(result, manifest)

      expect(registry.read(result.volumes["A"])).to eq(
        [7, { "plain" => 3, "text" => "ok" }]
      )
      packer = registry.factory.packer
      packer.write(3)
      expect(packer.full_pack).to eq("\x03".b)
    end
  end

  it "rejects a type outside the sole formal registration" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [ext(0x05, [1].pack("n"))])
      builder = MessagePack::Archive::ManifestBuilder.new
      builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be])
      builder.volume("A", path, {
        "0x05" => { "material" => "widget", "format" => "count16be" }
      })
      manifest = MessagePack::Archive::Manifest.load(signed_manifest(dir, builder))
      result = MessagePack::Archive::Consolidator.new(manifest).choose
      registry = MessagePack::Archive::FormalRegistry.from(result, manifest)

      expect do
        registry.factory.load(MessagePack::ExtensionValue.new(0x77, "x").to_msgpack)
      end.to raise_error(MessagePack::UnknownExtTypeError)
      expect { registry.entry_for(0x77) }.to raise_error(MessagePack::Archive::RegistryError)
    end
  end
end
