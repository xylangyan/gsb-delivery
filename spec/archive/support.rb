require "tmpdir"
require "fileutils"
require "json"
require "digest"

module ArchiveSpecHelpers
  def ext(type, payload)
    MessagePack::ExtensionValue.new(type, payload.dup.force_encoding(Encoding::BINARY))
  end

  def pack_frames(values)
    packer = MessagePack::Packer.new
    values.each { |value| packer.write(value) }
    packer.to_str
  end

  def write_volume(directory, name, values)
    path = File.join(directory, "#{name}.msgpack")
    File.binwrite(path, pack_frames(values))
    path
  end

  def signed_manifest(directory, builder)
    path = File.join(directory, "signed-manifest.json")
    builder.write(path)
    path
  end

  def load_frames(path)
    MessagePack::Archive::FrameReader.scan(File.binread(path))
  end

  def ext_nodes(frame)
    entries = []
    frame.node.walk do |node, path|
      entries << [path, node] if node.is_a?(MessagePack::Archive::ExtNode)
    end
    entries
  end
end

RSpec.configure do |config|
  config.include ArchiveSpecHelpers, archive: true
end
