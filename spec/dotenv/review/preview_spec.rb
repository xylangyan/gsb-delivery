require "spec_helper"

RSpec.describe Dotenv::Review::Preview do
  # A large volume: 400 independent assignments in blocks of 50 lines, with
  # KEY_200 referencing KEY_100.
  let(:lines) do
    400.times.map { |i| "KEY_%03d=value_%d" % [i, i] }.tap do |lines|
      lines[200] = "KEY_200=${KEY_100}"
    end
  end
  let(:old_text) { lines.join("\n") + "\n" }
  let(:new_text) { old_text.sub("KEY_100=value_100", "KEY_100=value_999") }
  let(:preview) { Dotenv::Review::Preview.new(old_text, block_lines: 50) }

  it "rescans only the blocks overlapping the correction" do
    result = preview.update(new_text)
    expect(result.rescanned_blocks).to eq([2])
    expect(result.reused_blocks).to eq([0, 1, 3, 4, 5, 6, 7])
  end

  it "streams affected results without waiting for every independent block" do
    streamed = []
    result = preview.update(new_text) { |change| streamed << change }
    expect(streamed).not_to be_empty
    expect(streamed).to eq(result.affected)
    expect(result.affected.map(&:key)).to contain_exactly("KEY_100", "KEY_200")
    expect(result.affected.map(&:kind).uniq).to eq([:value])
  end

  it "propagates the correction through variable references" do
    result = preview.update(new_text)
    expect(result.index["KEY_100"]).to eq("value_999")
    expect(result.index["KEY_200"]).to eq("value_999")
  end

  it "keeps far away blocks and the old review queryable" do
    old_index = preview.index
    old_assignment = old_index.assignments_for("KEY_350").first
    result = preview.update(new_text)

    expect(old_index["KEY_350"]).to eq("value_350")
    expect(old_text.byteslice(old_assignment.range)).to eq("KEY_350=value_350")
    expect(result.index["KEY_350"]).to eq("value_350")
    expect(result.index.assignments_for("KEY_350").first.range).to eq(old_assignment.range)
  end

  it "reopens to results that match Dotenv's native reading item by item" do
    result = preview.update(new_text)
    verify = Dotenv::Review.verify(new_text)
    expect(verify).to be_match
    expect(result.index.to_h).to eq(verify.index.to_h)
    expect(result.index.to_h).to eq(Dotenv::Parser.call(new_text, overwrite: true))
  end

  context "when the edit lands inside a multiline value" do
    let(:old_text) { "Q=\"a\nb\"\nZ=1\nW=$Z\n" }
    let(:new_text) { "Q=\"a\nb\nc\"\nZ=1\nW=$Z\n" }
    let(:preview) { Dotenv::Review::Preview.new(old_text, block_lines: 2) }

    it "rebuilds the event stream exactly as a fresh review would" do
      result = preview.update(new_text)
      fresh = Dotenv::Review.index(new_text)
      expect(result.index.events.map(&:to_h)).to eq(fresh.events.map(&:to_h))
      expect(result.index.to_h).to eq(fresh.to_h)
    end
  end

  context "when a quote edit swallows later blocks" do
    let(:old_text) do
      "N=\"甲\r\n# 说明\r\nK=extra\r\n尾\"\r\nBAD ??\r\nOK=2\r\n# 合法注释\r\n" +
        30.times.map { |i| "PAD_%02d=%d" % [i, i] }.join("\r\n") + "\r\n"
    end
    let(:new_text) { old_text.sub("尾\"\r\n", "尾\r\n").sub("OK=2\r\n", "OK=2\"\r\n") }
    let(:preview) { Dotenv::Review::Preview.new(old_text, block_lines: 4) }

    it "realigns after the swallowed region and matches a fresh review" do
      result = preview.update(new_text)
      expect(result.rescanned_blocks.size).to be < 4
      expect(result.index.to_h).to eq(Dotenv::Review.index(new_text).to_h)
      expect(result.index["N"]).to eq("甲\n# 说明\nK=extra\n尾\nBAD ??\nOK=2")
      expect(result.index["PAD_29"]).to eq("29")
      expect(Dotenv::Review.verify(new_text)).to be_match
    end
  end
end
