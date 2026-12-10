# encoding: ascii-8bit
require "spec_helper"
require "msgpack/archive"
require_relative "support"

describe MessagePack::Archive::FrameReader, archive: true do
  it "returns the exact source bytes for every frame" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [
        { "ts" => 10, "payload" => ext(0x21, [7].pack("n")) },
        ext(0x21, [7].pack("n")),
        [1, { "nested" => ext(0x22, [1].pack("N")) }]
      ])

      frames = load_frames(path)
      expect(frames.size).to eq(3)
      frames.each do |frame|
        expect(frame.bytes).to eq(File.binread(path).byteslice(frame.offset, frame.length))
        expect(frame.offset + frame.length).to eq(frames[frame.ordinal + 1]&.offset || File.size(path))
        expect(frame.node.full_bytes).to eq(frame.bytes)
        expect(frame.bytes.bytesize).to eq(frame.length)
      end
    end
  end

  it "reopens ext headers and payloads without depending on the standard unpacker" do
    Dir.mktmpdir do |dir|
      path = write_volume(dir, "volume", [
        { "a" => ext(-1, "\x00" * 6), "b" => ext(0x21, "\x01\x02") }
      ])

      frame = load_frames(path).first
      paths = {}
      frame.node.walk do |node, path|
        paths[path] = [node.ext_type, node.payload, node.family] if node.is_a?(MessagePack::Archive::ExtNode)
      end

      expect(paths[[1]][0]).to eq(-1)
      expect(paths[[1]][1]).to eq("\x00" * 6)
      expect(paths[[3]][0]).to eq(0x21)
      expect(paths[[3]][1]).to eq("\x01\x02")
      expect(paths[[3]][2]).to eq(:fixext2)
    end
  end

  it "rejects a declared boundary that cuts through a frame" do
    expect do
      MessagePack::Archive::FrameReader.parse_value("\x92\x01".b, 0)
    end.to raise_error(MessagePack::Archive::FrameFormatError)
  end
end
