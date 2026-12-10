# frozen_string_literal: true
# rubocop:todo all

require "spec_helper"

describe BSON::TimestampPrefix do
  let(:timestamp) { BSON::Timestamp.new(1, 255) }

  describe ".complete_for" do
    it "encodes the increment before the seconds" do
      expect(described_class.complete_for(timestamp).to_hex).to eq("ff00000001000000")
    end

    it "reads the bytes back through the BSON decoder" do
      decoded = described_class.complete_for(timestamp).to_timestamp
      expect(decoded).to eq(timestamp)
    end
  end

  describe "#covered_by?" do
    it "treats the empty prefix as covering everything" do
      expect(described_class.complete_for(timestamp).covered_by?(described_class.all)).to be(true)
    end

    it "does not treat a complete prefix as covering its ancestors" do
      expect(described_class.all.covered_by?(described_class.complete_for(timestamp))).to be(false)
    end

    it "compares raw bytes" do
      expect(described_class.parse("00 01").covered_by?(described_class.parse("00"))).to be(true)
    end
  end

  describe "#cardinality" do
    it "counts the complete timestamps a prefix names" do
      expect(described_class.all.cardinality).to eq(2**64)
      expect(described_class.parse("00").cardinality).to eq(2**56)
      expect(described_class.complete_for(timestamp).cardinality).to eq(1)
    end
  end

  describe "#<=>" do
    it "orders by raw bytes" do
      low = described_class.parse("00 01")
      high = described_class.parse("ff 00")
      expect(low <=> high).to eq(-1)
      expect([high, low].sort).to eq([low, high])
    end
  end

  describe "unsigned components" do
    it "round-trips the high bit" do
      high = BSON::Timestamp.new(0xffffffff, 0xffffffff)
      prefix = described_class.complete_for(high)
      expect(prefix.to_hex).to eq("ffffffffffffffff")
      expect(prefix.to_timestamp).to eq(high)
    end
  end
end

describe BSON::TimestampPrefixPlan do
  let(:timestamp) { BSON::Timestamp.new }

  def prefix_hexes(plan)
    plan.prefixes.map(&:to_hex)
  end

  describe "one increment pair" do
    let(:plan) do
      described_class.build([
        [BSON::Timestamp.new(1, 255), BSON::Timestamp.new(1, 256)],
      ])
    end

    it "issues two complete prefixes, lower bytes first" do
      expect(plan.ticket_count).to eq(2)
      expect(prefix_hexes(plan)).to eq(%w[
        0001000001000000
        ff00000001000000
      ])
    end

    it "does not join the pair into one contiguous byte range" do
      plan.prefixes.each { |prefix| expect(prefix.complete?).to be(true) }
    end
  end

  describe "a full increment block" do
    let(:plan) do
      described_class.build([
        [BSON::Timestamp.new(1, 0), BSON::Timestamp.new(1, 0xffffffff)],
      ])
    end

    it "issues one run of 2^32 complete prefixes" do
      expect(plan.ticket_count).to eq(2**32)
      expect(plan.segments.length).to eq(1)
    end

    it "reports the first, last and middle tickets in byte order" do
      expect(plan.ticket(1).to_hex).to eq("0000000001000000")
      expect(plan.ticket(2).to_hex).to eq("0000000101000000")
      expect(plan.ticket(2**31).to_hex).to eq("7fffffff01000000")
      expect(plan.ticket(2**32).to_hex).to eq("ffffffff01000000")
    end

    it "decodes seconds and increments through the BSON reader" do
      [1, 2, 2**31, 2**32].each do |number|
        ticket = plan.ticket(number)
        expect(ticket.seconds).to eq(1)
        expect(ticket.prefix.to_timestamp).to eq(
          BSON::Timestamp.new(1, ticket.increment)
        )
      end
    end

    it "finds the covering ticket in byte order" do
      expect(plan.ticket_for(BSON::Timestamp.new(1, 0)).number).to eq(1)
      expect(plan.ticket_for(BSON::Timestamp.new(1, 255)).number).to eq(4278190081)
      expect(plan.ticket_for(BSON::Timestamp.new(1, 0xffffffff)).number).to eq(2**32)
    end
  end

  describe "the whole space with one revoked timestamp" do
    let(:plan) do
      described_class.build(
        :all,
        nil,
        revoked: [
          [BSON::Timestamp.new(1, 256), BSON::Timestamp.new(1, 256)],
        ]
      )
    end

    it "issues 2040 tickets" do
      expect(plan.ticket_count).to eq(2040)
    end

    it "does not cover the revoked timestamp" do
      expect(plan).not_to include(BSON::Timestamp.new(1, 256))
    end

    it "covers the timestamps on either side" do
      expect(plan).to include(BSON::Timestamp.new(0, 0xffffffff))
      expect(plan).to include(BSON::Timestamp.new(1, 255))
      expect(plan).to include(BSON::Timestamp.new(1, 257))
    end
  end

  describe "the whole space with one revoked timestamp and a prior signature" do
    let(:signed) { BSON::Timestamp.new(1, 255) }
    let(:plan) do
      described_class.build(
        :all,
        [signed],
        revoked: [
          [BSON::Timestamp.new(1, 256), BSON::Timestamp.new(1, 256)],
        ]
      )
    end

    it "issues 3825 tickets" do
      expect(plan.ticket_count).to eq(3825)
    end

    it "retains the signed prefix byte for byte" do
      ticket = plan.ticket_for(signed)
      expect(ticket.to_hex).to eq("ff00000001000000")
      expect(ticket.previously_signed?).to be(true)
      expect(ticket.timestamp).to eq(signed)
    end

    it "does not allow the signed ticket to cover the revoked timestamp" do
      expect(plan).not_to include(BSON::Timestamp.new(1, 256))
    end
  end

  describe "a withdrawn timestamp inside a two byte prior signature" do
    it "rejects the plan" do
      expect {
        described_class.build(
          :all,
          [BSON::TimestampPrefix.parse("0001")],
          revoked: [
            [BSON::Timestamp.new(1, 256), BSON::Timestamp.new(1, 256)],
          ]
        )
      }.to raise_exception(described_class::ConflictError)
    end
  end

  describe "overlapping prior signatures" do
    it "rejects the plan and names both batches" do
      expect {
        described_class.build(:all, [[1, "00"], [2, "0001"]])
      }.to raise_exception(described_class::ConflictError, /batch 1.*batch 2/)
    end

    it "rejects identical prior signatures" do
      expect {
        described_class.build(:all, ["00", "00"])
      }.to raise_exception(described_class::ConflictError)
    end
  end

  describe "a prior signature outside the permitted set" do
    it "rejects the plan" do
      expect {
        described_class.build(
          [[BSON::Timestamp.new(1, 0), BSON::Timestamp.new(1, 100)]],
          [BSON::Timestamp.new(1, 101)]
        )
      }.to raise_exception(described_class::ConflictError)
    end
  end

  describe "receipt" do
    let(:plan) do
      described_class.build(
        :all,
        [BSON::Timestamp.new(1, 255)],
        revoked: [
          [BSON::Timestamp.new(1, 256), BSON::Timestamp.new(1, 256)],
        ]
      )
    end

    it "round trips through JSON" do
      receipt = plan.receipt
      restored = BSON::TimestampPrefixReceipt.from_json(receipt.to_json)
      expect(restored.ticket_count).to eq(plan.ticket_count)
      expect(restored.to_a).to eq(receipt.to_a)
    end

    it "answers the ticket at a position" do
      receipt = plan.receipt
      expect(receipt.ticket(1).to_hex).to eq(plan.ticket(1).to_hex)
      expect(receipt.ticket(2041).to_hex).to eq("ff00000001000000")
      expect(receipt.ticket(3825).to_hex).to eq("ffff")
    end

    it "answers the ticket covering a timestamp" do
      receipt = plan.receipt
      signed_ticket = receipt.ticket_for(BSON::Timestamp.new(1, 255))
      expect(signed_ticket.number).to eq(2041)
      expect(receipt.ticket_for(BSON::Timestamp.new(1, 256))).to eq(nil)
      last_ticket = receipt.ticket_for(BSON::Timestamp.new(0xffffffff, 0xffffffff))
      expect(last_ticket.number).to eq(3825)
    end
  end

  describe "a large receipt" do
    let(:plan) do
      described_class.build([
        [BSON::Timestamp.new(1, 0), BSON::Timestamp.new(1, 0xffffffff)],
      ])
    end

    it "stays compact and answers random positions" do
      receipt = plan.receipt
      expect(receipt.to_json.bytesize).to be < 16 * 1024
      expect(receipt.ticket_count).to eq(2**32)
      expect(receipt.ticket(1).to_hex).to eq("0000000001000000")
      expect(receipt.ticket(2**32).to_hex).to eq("ffffffff01000000")
      expect(receipt.ticket(123456789).to_hex).to eq("075bcd1401000000")
    end
  end

  describe "unsigned boundary" do
    it "covers the largest timestamp with the empty prefix" do
      largest = BSON::Timestamp.new(0xffffffff, 0xffffffff)
      plan = described_class.build(:all)
      ticket = plan.ticket_for(largest)
      expect(ticket.to_hex).to eq("")
      expect(ticket.prefix).to eq(BSON::TimestampPrefix.all)
    end
  end
end
