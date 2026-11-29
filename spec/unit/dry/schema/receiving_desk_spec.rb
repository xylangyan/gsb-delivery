# frozen_string_literal: true

require "dry/schema/receiving_desk"

RSpec.describe Dry::Schema::ReceivingDesk do
  subject(:desk) { described_class.new(schemas: schemas, rule_versions: rule_versions) }

  let(:schemas) do
    {
      "v1" => Dry::Schema.Params do
        required(:entry).filled(:integer)
        required(:group).filled(:string)
        required(:order).filled(:integer)
        required(:code).filled(:string, format?: /\A[0-9]+\z/)
      end,
      "v2" => Dry::Schema.Params do
        required(:entry).filled(:integer)
        required(:group).filled(:string)
        required(:order).filled(:integer)
        required(:code).filled(:string, format?: /\A(?:0|[1-9][0-9]*)\z/)
      end
    }
  end

  let(:rule_versions) { { "甲" => "v1", "乙" => "v1" } }

  let(:initial_lines) do
    [
      { entry: 1, group: "甲", order: 1, code: "007" },
      { entry: 2, group: "乙", order: 2, code: "7" },
      { entry: 3, group: "乙", order: 3, code: "坏" }
    ]
  end

  def correction
    desk.correct(
      withdraws: [1],
      changes: [{ entry: 4, group: "甲", order: 3, code: "007" }],
      moves: { 3 => 1 },
      rule_version_changes: { "甲" => "v2" }
    )
  end

  describe "#receive" do
    it "rejects an unknown initial rule version" do
      expect {
        described_class.new(schemas: schemas, rule_versions: { "甲" => "nope" })
      }.to raise_error(ArgumentError, /unknown rule version "nope"/)
    end

    it "validates every line once and converts validated box codes" do
      receipt = desk.receive(initial_lines)

      rows = receipt.page(limit: 10).rows
      expect(rows.map(&:entry)).to eql([1, 2, 3])
      expect(rows[0]).to be_valid
      expect(rows[0].converted_code).to be(7)
      expect(rows[1].converted_code).to be(7)
      expect(rows[2]).not_to be_valid
      expect(rows[2].errors).to eql(code: ["is in invalid format"])
      expect(desk.metrics.validation_count).to be(3)
    end

    it "marks every valid line sharing a converted code as duplicate" do
      receipt = desk.receive(initial_lines)
      rows = receipt.page(limit: 10).rows

      expect(rows[0]).to be_duplicate
      expect(rows[1]).to be_duplicate
      expect(rows[2]).not_to be_duplicate
      expect(rows[0]).not_to be_storable
      expect(rows[1]).not_to be_storable
      expect(receipt.member_count(7)).to be(2)
    end

    it "keeps invalid lines out of the duplicate index" do
      receipt = desk.receive(initial_lines)

      expect(receipt.member_count(nil)).to be(0)
    end

    it "rejects a second initial list" do
      desk.receive(initial_lines)

      expect { desk.receive(initial_lines) }
        .to raise_error(ArgumentError, /already received/)
    end
  end

  describe "#correct" do
    before { desk.receive(initial_lines) }

    it "publishes the whole correction as one new receipt" do
      receipt = correction

      expect(receipt.revision_number).to be(2)
      expect(desk.latest_receipt).to be(receipt)
      expect(desk.receipt(1).revision_number).to be(1)
    end

    it "revalidates only the added line" do
      desk.metrics.reset!

      correction

      expect(desk.metrics.validation_count).to be(1)
    end

    it "publishes the final order C, B, D with the new rule version" do
      rows = correction.page(limit: 10).rows

      expect(rows.map(&:entry)).to eql([3, 2, 4])
      expect(rows.map(&:position)).to eql([1, 2, 3])

      expect(rows[0].entry).to be(3)
      expect(rows[0]).not_to be_valid
      expect(rows[0].errors).to eql(code: ["is in invalid format"])

      expect(rows[1].entry).to be(2)
      expect(rows[1]).to be_valid
      expect(rows[1].converted_code).to be(7)
      expect(rows[1]).not_to be_duplicate
      expect(rows[1]).to be_storable

      expect(rows[2].entry).to be(4)
      expect(rows[2]).not_to be_valid
      expect(rows[2].errors).to eql(code: ["is in invalid format"])
    end

    it "leaves the old receipt showing the original collision, order and error" do
      correction
      old = desk.receipt(1)

      rows = old.page(limit: 10).rows
      expect(rows.map(&:entry)).to eql([1, 2, 3])
      expect(rows[0]).to be_duplicate
      expect(rows[1]).to be_duplicate
      expect(rows[2]).not_to be_valid
      expect(rows[2].position).to be(3)
    end

    it "still answers the first code lookup on the old receipt with A and B" do
      correction
      members = desk.receipt(1).code_page(7, limit: 10).rows

      expect(members.map(&:entry)).to eql([1, 2])
      expect(members.map(&:member_position)).to eql([1, 2])
      expect(members.map(&:position)).to eql([1, 2])
      expect(desk.receipt(1).member_count(7)).to be(2)
      expect(desk.receipt(2).member_count(7)).to be(1)
    end

    it "restores storability automatically once the duplicate is resolved" do
      correction
      receipt = desk.correct(withdraws: [4])

      row = receipt.page(limit: 10).rows.find { |item| item.entry == 2 }
      expect(row).to be_storable
    end

    it "returns nil and publishes nothing for an ineffective correction" do
      desk.metrics.reset!

      expect(desk.correct).to be_nil
      expect(desk.metrics.validation_count).to be(0)
      expect(desk.latest_receipt.revision_number).to be(1)
    end

    it "does not revalidate a line that only moves" do
      desk.metrics.reset!

      desk.correct(moves: { 2 => 9 })

      expect(desk.metrics.validation_count).to be(0)
      expect(desk.latest_receipt.page(limit: 10).rows.map(&:order)).to eql([1, 3, 9])
    end

    it "revalidates a group when its rule version actually changes" do
      desk.metrics.reset!

      desk.correct(rule_version_changes: { "乙" => "v2" })

      expect(desk.metrics.validation_count).to be(2)
    end

    it "publishes a version switch for a group that currently has no lines" do
      empty_desk = described_class.new(
        schemas: schemas, rule_versions: { "丁" => "v1" }
      )
      empty_desk.receive([])

      receipt = empty_desk.correct(rule_version_changes: { "丁" => "v2" })

      expect(receipt.revision_number).to be(2)
      added = empty_desk.correct(
        changes: [{ entry: 9, group: "丁", order: 1, code: "007" }]
      )
      expect(added.page(limit: 5).rows.first).not_to be_valid
    end

    it "rejects an unknown move target" do
      expect { desk.correct(moves: { 99 => 1 }) }
        .to raise_error(ArgumentError, /unknown entry number/)
    end

    it "rejects colliding final sequence numbers" do
      expect { desk.correct(moves: { 3 => 2 }) }
        .to raise_error(ArgumentError, /duplicate final sequence number/)
    end
  end

  describe "paging" do
    before do
      desk.receive(initial_lines)
      correction
    end

    it "pages each revision independently" do
      old = desk.receipt(1)
      new = desk.receipt(2)

      expect(old.page(offset: 1, limit: 2).rows.map(&:entry)).to eql([2, 3])
      expect(new.page(offset: 1, limit: 2).rows.map(&:entry)).to eql([2, 4])
    end

    it "expands only the requested rows" do
      desk.metrics.reset!

      desk.receipt(1).page(offset: 1, limit: 2)
      desk.receipt(1).code_page(7, offset: 0, limit: 2)

      expect(desk.metrics.row_read_count).to be(4)
    end

    it "returns an empty page past the end" do
      expect(desk.receipt(2).page(offset: 99, limit: 20).rows).to eql([])
      expect(desk.receipt(2).code_page(999, limit: 20).rows).to eql([])
    end
  end

  describe "large lists" do
    let(:rule_versions) { { "甲" => "v1", "乙" => "v1", "丙" => "v1" } }

    it "keeps correction work proportional to the actual changes" do
      lines = initial_lines
      60_000.times do |index|
        lines << { entry: 4 + index, group: "乙", order: 4 + index, code: "7" }
      end
      39_997.times do |index|
        entry = 60_004 + index
        lines << { entry: entry, group: "丙", order: entry, code: entry.to_s }
      end

      first = desk.receive(lines)
      expect(first.total_count).to be(100_000)
      expect(first.member_count(7)).to be(60_002)

      desk.metrics.reset!
      second = desk.correct(
        withdraws: [1],
        changes: [{ entry: 100_001, group: "甲", order: 3, code: "007" }],
        moves: { 3 => 1 },
        rule_version_changes: { "甲" => "v2" }
      )

      expect(desk.metrics.validation_count).to be(1)
      expect(second.total_count).to be(100_000)
      expect(second.member_count(7)).to be(60_001)
      expect(first.member_count(7)).to be(60_002)

      old_tail = first.page(offset: 99_980, limit: 20)
      new_tail = second.page(offset: 99_980, limit: 20)
      old_members = first.code_page(7, offset: 60_002 - 20, limit: 20)
      new_members = second.code_page(7, offset: 60_001 - 20, limit: 20)

      expect(old_tail.rows.size).to be(20)
      expect(new_tail.rows.size).to be(20)
      expect(old_members.member_count - new_members.member_count).to be(1)
      expect(old_members.rows.first.position).to be(59_984)
      expect(new_members.rows.first.position).to be(59_984)
      expect(old_members.rows.first.member_position).to be(59_983)
      expect(new_members.rows.first.member_position).to be(59_982)
    end
  end

  describe "standalone schemas" do
    it "still validates params directly" do
      expect(schemas["v1"].call(initial_lines[0]).success?).to be(true)
      expect(schemas["v2"].call(initial_lines[0]).success?).to be(false)
    end
  end
end
