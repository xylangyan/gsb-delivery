require "spec_helper"

RSpec.describe Dotenv::Review do
  # The old CRLF draft: N's quoted value swallows three physical lines (the
  # K inside is value content, not an assignment), followed by a bad line,
  # a plain assignment, a legal comment and an export that cannot be
  # resolved in an empty environment.
  let(:text) { "N=\"甲\r\n# 说明\r\nK=extra\r\n尾\"\r\nBAD ??\r\nOK=2\r\n# 合法注释\r\nexport MISSING\r\n" }
  let(:index) { Dotenv::Review.index(text) }

  def byte_range(string)
    start = text.b.index(string.b)
    start...(start + string.bytesize)
  end

  describe "scanning the CRLF draft" do
    it "matches the multiline assignment as one event over the original bytes" do
      match = index.events.first
      expect(match.type).to eq(:match)
      expect(match.key).to eq("N")
      expect(match.range.begin).to eq(0)
      expect(match.range.end).to eq(text.b.index("\n", text.b.index("尾".b)))
    end

    it "treats the swallowed table lines as value content, not assignments" do
      contents = index.events.select { |event| event.type == :value_content }
      expect(contents.map(&:range)).to eq([
        byte_range("甲"),
        byte_range("# 说明"),
        byte_range("K=extra"),
        byte_range("尾")
      ])
      expect(contents.map(&:key).uniq).to eq(["N"])
      expect(index.key?("K")).to be(false)
    end

    it "reports the bad line with its half-open byte range" do
      bad = index.events.find { |event| event.type == :bad_line }
      expect(bad.range).to eq(byte_range("BAD ??"))
    end

    it "keeps the legal comment visible as a comment" do
      comment = index.events.find { |event| event.type == :comment }
      expect(comment.range).to eq(byte_range("# 合法注释"))
    end

    it "resolves values against an empty environment" do
      expect(index["N"]).to eq("甲\n# 说明\nK=extra\n尾")
      expect(index["OK"]).to eq("2")
    end

    it "records the export that fails to resolve after its match" do
      expect(index.resolution_errors.size).to eq(1)
      error = index.resolution_errors.first
      expect(error.key).to eq("MISSING")
      expect(error.range).to eq(byte_range("export MISSING\r"))
      expect(error.message).to include("unset variable")
    end
  end

  describe "report" do
    it "lists matches, bad lines, value content and resolution failures separately" do
      report = Dotenv::Review.report(text).to_s
      expect(report).to include("== Matches ==", "== Bad lines ==", "== Value content ==", "== Resolution errors ==")
      expect(report).to include("N [0, 32)")
      expect(report).to include("[33, 39) \"BAD ??\"")
      expect(report).to include("N [18, 25) \"K=extra\"")
      expect(report).to include("MISSING [63, 78)")
    end
  end

  describe ".verify" do
    it "matches Dotenv's native reading item by item" do
      clean = "A=1\nB=\"$A/x\"\nC='raw'\nMULTI=\"one\ntwo\"\n"
      result = Dotenv::Review.verify(clean)
      expect(result.native_error).to be_nil
      expect(result.mismatches).to be_empty
      expect(result).to be_match
    end

    it "surfaces the native parser error for unresolvable exports" do
      result = Dotenv::Review.verify(text)
      expect(result.native_error).to include("unset variable")
      expect(result).not_to be_match
    end
  end
end
