# Builds a small signed manifest and a canonical release from real volumes.
#
#   ruby examples/archive/build.rb /tmp/archive-example
#
$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__))
require "msgpack"
require "msgpack/archive"

root = File.expand_path(ARGV.fetch(0, "/tmp/archive-example"))
FileUtils.mkdir_p(root)

def ext(type, payload)
  MessagePack::ExtensionValue.new(type, payload.dup.force_encoding(Encoding::BINARY))
end

def write_volume(path, values)
  packer = MessagePack::Packer.new
  values.each { |value| packer.write(value) }
  File.binwrite(path, packer.full_pack)
end

# Two old terminals: the same extension id (0x06) means "widget count" in one
# volume and "opaque vendor tag" in the other; type 0x05 and 0x09 are aliases
# for the same widget material.
write_volume(File.join(root, "first.msgpack"), [
  { "ts" => 100, "payload" => ext(0x05, [42].pack("n")) },
  ext(0x06, [7].pack("N")),
  { "ts" => 300, "note" => ext(0x0f, "legacy-brand") }
])
write_volume(File.join(root, "second.msgpack"), [
  { "ts" => 200, "payload" => ext(0x09, [120_000].pack("N")) },
  ext(0x05, [9].pack("n"))
])

builder = MessagePack::Archive::ManifestBuilder.new
builder.material("widget", allowed_types: [0x21], allowed_formats: %w[count16be count32be],
                 description: "widget count")
builder.material("vendor", retention: true)
builder.volume("first", File.join(root, "first.msgpack"), {
  "5" => { "material" => "widget", "format" => "count16be" },
  "6" => { "material" => "widget", "format" => "count32be" },
  "15" => { "material" => "vendor", "label" => "legacy-brand" }
}, frozen: { 2 => [3] }, capacity_bytes: File.size(File.join(root, "first.msgpack")) + 16)
builder.volume("second", File.join(root, "second.msgpack"), {
  "9" => { "material" => "widget", "format" => "count32be" },
  "5" => { "material" => "widget", "format" => "count16be" }
}, capacity_bytes: File.size(File.join(root, "second.msgpack")) + 4)
manifest_path = File.join(root, "signed-manifest.json")
builder.write(manifest_path)

manifest = MessagePack::Archive::Manifest.load(manifest_path)
result = MessagePack::Archive::Consolidator.new(manifest).choose
if result.is_a?(MessagePack::Archive::Deliverable)
  release = MessagePack::Archive::Publisher.new(manifest, result).publish(File.join(root, "release"))
  puts "delivered #{release}: #{result.changed_frames} changed frames"
  puts "registry: #{result.registry.inspect}"
else
  puts "conflict: #{result.conflicts.inspect}"
  exit 1
end
