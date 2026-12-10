require "spec_helper"

RSpec.describe Dotenv::Review::Comparison do
  let(:old_text) { "N=\"甲\r\n# 说明\r\nK=extra\r\n尾\"\r\nBAD ??\r\nOK=2\r\n# 合法注释\r\nexport MISSING\r\n" }

  describe "the next revision, where only two quotes changed" do
    # The closing quote after 尾 is removed and a new one is added after
    # OK=2: N's match starts before the edit range and swallows the
    # original OK.
    let(:new_text) { "N=\"甲\r\n# 说明\r\nK=extra\r\n尾\r\nBAD ??\r\nOK=2\"\r\n# 合法注释\r\nexport MISSING\r\n" }
    let(:comparison) { Dotenv::Review.compare(old_text, new_text) }
    let(:new_index) { Dotenv::Review.index(new_text) }

    it "extends N's match from before the edit range over the original OK" do
      assignment = new_index.assignments_for("N").first
      first_edit = old_text.b.index("尾".b) + "尾".bytesize
      expect(assignment.range.begin).to be < first_edit
      expect(assignment.range).to cover(old_text.b.index("OK=2"))
      expect(assignment.value).to eq("甲\n# 说明\nK=extra\n尾\nBAD ??\nOK=2")
    end

    it "no longer counts OK and the table lines as assignments" do
      expect(new_index.key?("OK")).to be(false)
      expect(new_index.key?("K")).to be(false)
      contents = new_index.events.select { |event| event.type == :value_content }
      expect(contents.map(&:key).uniq).to eq(["N"])
    end

    it "reports N and OK as business value changes" do
      expect(comparison.value_changes.map(&:key)).to contain_exactly("N", "OK")
      removed = comparison.value_changes.find { |change| change.key == "OK" }
      expect(removed.old_value).to eq("2")
      expect(removed.new_value).to be_nil
    end

    it "points at N's match start as the earliest affected position" do
      expect(comparison.earliest_position).to eq(0)
    end
  end

  describe "two reviewers over the same draft" do
    let(:base) { "HOST=example.com\nURL=\"https://$HOST/path\"\nPORT=8080\n" }
    # 甲 only rewrites a literal with the same value.
    let(:jia) { base.sub("PORT=8080", "PORT=\"8080\"") }
    # 乙 changes a value that later variable substitution depends on.
    let(:yi) { base.sub("HOST=example.com", "HOST=example.org") }
    let(:board) do
      Dotenv::Review::Board.new.tap do |board|
        board.register(:old, base)
        board.register(:jia, jia)
        board.register(:yi, yi)
      end
    end

    it "keeps the indexes of the old version and both drafts" do
      expect(board.names).to contain_exactly(:old, :jia, :yi)
      expect(board[:old]["PORT"]).to eq("8080")
    end

    it "classifies 甲's edit as a source boundary fix only" do
      comparison = board.compare(:old, :jia)
      expect(comparison.value_changes).to be_empty
      expect(comparison.source_boundary_changes.map(&:key)).to eq(["PORT"])
      expect(comparison.earliest_position).to eq(jia.index("PORT"))
    end

    it "classifies 乙's edit as business value changes, including dependents" do
      comparison = board.compare(:old, :yi)
      expect(comparison.source_boundary_changes).to be_empty
      expect(comparison.value_changes.map(&:key)).to contain_exactly("HOST", "URL")
      url = comparison.value_changes.find { |change| change.key == "URL" }
      expect(url.old_value).to eq("https://example.com/path")
      expect(url.new_value).to eq("https://example.org/path")
      expect(url.earliest_position).to eq(yi.index("URL"))
      expect(comparison.earliest_position).to eq(0)
    end
  end

  describe "the merged revision" do
    # Merging the reviews moved two closing quotes: the first K now sits
    # inside N's new multiline value while a second same-named assignment
    # is still consumed by a later variable.
    let(:merged) { "N=\"start\nK=inside\nend\"\nK=real\nUSE=$K\n" }
    let(:index) { Dotenv::Review.index(merged) }
    let(:receipt) { index.receipt("K") }

    it "explains both real occurrences of K as the merged version sees them" do
      occurrences = receipt[:occurrences]
      expect(occurrences.size).to eq(2)
      expect(occurrences.first.nature).to eq(:value_content)
      expect(occurrences.first.range).to eq(merged.index("K=inside")...(merged.index("K=inside") + "K=inside".bytesize))
      expect(occurrences.last.nature).to eq(:assignment)
      expect(occurrences.last.value).to eq("real")
    end

    it "resolves the second occurrence and its downstream consumer" do
      expect(receipt[:value]).to eq("real")
      expect(receipt[:dependents].map(&:key)).to eq(["USE"])
      expect(index["USE"]).to eq("real")
    end
  end
end
