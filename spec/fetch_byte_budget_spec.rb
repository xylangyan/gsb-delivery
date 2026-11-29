# frozen_string_literal: true

require "kafka"

KIB = 1024 unless defined?(KIB)

RSpec.describe Kafka::FetchByteBudget do
  let(:allowance) { 240 * KIB }
  let(:budget) { described_class.new(round_allowance: allowance) }

  def receipt(key, bound, **options)
    budget.register_request(key, bound, broker_id: :broker_a, **options)
  end

  describe "#register_request" do
    it "covers requests that fit the round's own allowance without a loan" do
      r = receipt(:p, 32 * KIB)

      expect(r.borrowed_bytes).to eq(0)
      expect(budget.round_reserved).to eq(32 * KIB)
      expect(budget.round_remaining).to eq((240 - 32) * KIB)
      expect(budget.outstanding_loan).to eq(0)
    end

    it "borrows next-round allowance for a legitimate oversized first batch" do
      r = receipt(:q, 280 * KIB)

      expect(r.borrowed_bytes).to eq(40 * KIB)
      expect(budget.round_ceiling).to eq(280 * KIB)
      expect(budget.outstanding_loan).to eq(40 * KIB)
      expect(budget.round_remaining).to eq(0)
    end

    it "rejects an upper bound that neither the current nor next round can cover" do
      expect {
        receipt(:r, 500 * KIB)
      }.to raise_error(Kafka::FetchByteBudget::NotEnoughAllowance)

      expect(budget.unserviceable?(:r)).to eq(true)
      reason = budget.unserviceable_reasons.fetch(:r)
      expect(reason.fetch(:upper_bound)).to eq(500 * KIB)
      expect(reason.fetch(:reason)).to eq(:upper_bound_exceeds_available_allowance)
    end

    it "still allows other partitions after one partition is unserviceable" do
      begin
        receipt(:huge, 500 * KIB)
      rescue Kafka::FetchByteBudget::NotEnoughAllowance
      end

      r = receipt(:p, 32 * KIB)
      expect(r.reserved_bytes).to eq(32 * KIB)
    end

    it "allows at most one over-limit request per round" do
      receipt(:q, 280 * KIB)

      expect {
        receipt(:p, 32 * KIB)
      }.to raise_error(Kafka::FetchByteBudget::BorrowSlotTaken)
    end

    it "does not count a fitting request as the round's over-limit request" do
      receipt(:p, 32 * KIB)
      over_limit = receipt(:q, 272 * KIB)

      expect(over_limit.borrowed_bytes).to eq(64 * KIB)
      expect(budget.outstanding_loan).to eq(64 * KIB)
    end

    it "never lets a loan exceed the next round's own allowance" do
      receipt(:p, 100 * KIB)

      expect {
        receipt(:big, 400 * KIB)
      }.to raise_error(Kafka::FetchByteBudget::NotEnoughAllowance)
    end
  end

  describe "#settle_request" do
    it "books actual body bytes against the partition across leader changes" do
      r = receipt(:q, 280 * KIB, broker_id: :broker_a)
      budget.settle_request(r, 280 * KIB)

      expect(budget.spent_for(:q)).to eq(280 * KIB)
      expect(budget.service_count_for(:q)).to eq(1)
      expect(budget.round_spent).to eq(280 * KIB)
    end

    it "repays the unused part of a loan once the actual body is known" do
      receipt(:r, 200 * KIB)
      over = receipt(:q, 260 * KIB)
      expect(over.borrowed_bytes).to eq(220 * KIB)

      budget.settle_request(over, 250 * KIB)

      expect(over.borrowed_used).to eq(210 * KIB)
      expect(over.borrowed_repaid).to eq(10 * KIB)
    end

    it "refuses to settle more bytes than were reserved" do
      r = receipt(:p, 32 * KIB)

      expect {
        budget.settle_request(r, 33 * KIB)
      }.to raise_error(ArgumentError)
    end

    it "keeps a failed probe's borrowing slot consumed for the round" do
      probe = receipt(:r, 280 * KIB)
      budget.fail_request(probe)

      expect(probe).to be_failed
      expect(probe.paid_bytes).to eq(0)
      expect {
        receipt(:p, 32 * KIB)
      }.to raise_error(Kafka::FetchByteBudget::BorrowSlotTaken)
    end

    it "counts a duplicated fetch of the same batch as fresh link usage" do
      first = receipt(:q, 280 * KIB, segment_id: 0)
      budget.settle_request(first, 280 * KIB)

      expect {
        budget.advance_round
      }.not_to raise_error

      duplicate = budget.register_duplicate(:q, 280 * KIB, broker_id: :broker_b, segment_id: 0)
      budget.settle_request(duplicate, 280 * KIB)

      expect(budget.spent_for(:q)).to eq(560 * KIB)
      expect(budget.service_count_for(:q)).to eq(2)
    end
  end

  describe "a response arriving one round late" do
    it "keeps the bytes booked to the registering round" do
      probe = receipt(:r, 200 * KIB, segment_id: 0, broker_id: :broker_b)

      budget.advance_round

      expect(budget.incoming_loan(1)).to eq(0)
      expect(budget.current_round).to eq(1)

      budget.settle_request(probe, 160 * KIB)

      expect(budget.round_spent(0)).to eq(160 * KIB)
      expect(budget.round_spent(1)).to eq(0)
      expect(probe.borrowed_repaid).to eq(0)
    end

    it "reserves the full loan until the late response settles, then repays" do
      receipt(:p, 32 * KIB)
      probe = receipt(:r, 240 * KIB)
      expect(probe.borrowed_bytes).to eq(32 * KIB)

      budget.advance_round
      expect(budget.incoming_loan(1)).to eq(32 * KIB)
      expect(budget.own_capacity(1)).to eq(208 * KIB)

      budget.settle_request(probe, 220 * KIB)
      expect(budget.incoming_loan(1)).to eq(12 * KIB)

      next_round_small = receipt(:p, 32 * KIB)
      expect(next_round_small.borrowed_bytes).to eq(0)
    end
  end

  describe "a connection dropping mid-body" do
    it "exposes paid bytes and the remainder still to reserve" do
      r = receipt(:q, 280 * KIB)
      budget.settle_request(r, 100 * KIB, status: Kafka::FetchReceipt::PARTIAL)

      expect(r).to be_partial
      expect(r.paid_bytes).to eq(100 * KIB)
      expect(r.outstanding_bytes).to eq(180 * KIB)
      expect(r.borrowed_repaid).to eq(0)
      expect(budget.service_count_for(:q)).to eq(0)
    end

    it "counts the completed retry as the service opportunity" do
      r = receipt(:q, 280 * KIB)
      budget.settle_request(r, 100 * KIB, status: Kafka::FetchReceipt::PARTIAL)
      budget.advance_round

      retry_receipt = receipt(:q, 180 * KIB, segment_id: 0)
      budget.settle_request(retry_receipt, 180 * KIB)

      expect(budget.spent_for(:q)).to eq(280 * KIB)
      expect(budget.service_count_for(:q)).to eq(1)
    end
  end

  describe "#advance_round and reports" do
    it "reduces the next round by an incoming loan and restores repaid bytes" do
      q = receipt(:q, 280 * KIB)
      budget.settle_request(q, 250 * KIB)
      expect(q.borrowed_used).to eq(10 * KIB)
      expect(q.borrowed_repaid).to eq(30 * KIB)

      budget.advance_round

      expect(budget.incoming_loan(1)).to eq(10 * KIB)
      expect(budget.round_ceiling(1)).to eq(230 * KIB)

      report = budget.round_report(1)
      expect(report.fetch(:allowance)).to eq(240 * KIB)
      expect(report.fetch(:incoming_loan)).to eq(10 * KIB)
      expect(report.fetch(:ceiling)).to eq(230 * KIB)
    end

    it "reports every round within its committed total" do
      q = receipt(:q, 280 * KIB)
      budget.settle_request(q, 280 * KIB)
      budget.advance_round

      p = receipt(:p, 32 * KIB)
      budget.settle_request(p, 32 * KIB)

      expect(budget.round_report(0).fetch(:within_commitment)).to eq(true)
      expect(budget.round_report(1).fetch(:within_commitment)).to eq(true)
      expect(budget.reports.map { |r| r.fetch(:round) }).to eq([0, 1])
    end
  end
end
