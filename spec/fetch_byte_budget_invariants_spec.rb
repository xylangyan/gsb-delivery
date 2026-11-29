# frozen_string_literal: true

require "kafka"

KIB = 1024 unless defined?(KIB)

# Randomized invariant checks for the byte ledger. The scenario spec pins the
# concrete P/Q/R numbers; this one shakes the same rules with random bounds,
# bodies and partial settlements.
RSpec.describe Kafka::FetchByteBudget, "invariants" do
  let(:allowance) { 240 * KIB }
  let(:budget) { described_class.new(round_allowance: allowance) }
  let(:rng) { Random.new(1109) }

  def run_rounds(number_of_rounds)
    pending = []

    number_of_rounds.times do
      4.times do
        bound = rng.rand(1..(2 * allowance))
        receipt = begin
          budget.register_request(
            :"partition_#{rng.rand(3)}",
            bound,
            broker_id: "broker-#{rng.rand(2)}"
          )
        rescue described_class::NotEnoughAllowance, described_class::BorrowSlotTaken
          nil
        end
        pending << receipt if receipt
      end

      pending.each do |receipt|
        next unless receipt.pending?

        actual = rng.rand(0..receipt.reserved_bytes)
        if rng.rand(3).zero?
          budget.settle_request(receipt, actual, status: Kafka::FetchReceipt::PARTIAL)
        else
          budget.settle_request(receipt, actual)
        end
      end
      pending.clear

      budget.advance_round
    end
  end

  it "never reserves or settles a round beyond its committed total" do
    run_rounds(6)

    (0...budget.current_round).each do |round|
      expect(budget.round_reserved(round)).to be <= budget.round_ceiling(round)
      expect(budget.round_spent(round)).to be <= budget.round_ceiling(round)
    end
  end

  it "keeps every loan within the next round's allowance and the slot unique" do
    run_rounds(6)

    (0...budget.current_round).each do |round|
      expect(budget.outgoing_loan(round)).to be <= allowance
      over_limit = budget.events.count do |event|
        event[:event] == :register && event[:round] == round && event[:over_limit]
      end
      expect(over_limit).to be <= 1
    end
  end

  it "keeps the own-allowance portion of every round inside its own capacity" do
    run_rounds(6)

    (0...budget.current_round).each do |round|
      own_reserved = budget.receipts_for_round(round).sum do |receipt|
        receipt.reserved_bytes - receipt.borrowed_bytes
      end
      expect(own_reserved).to be <= budget.own_capacity(round)
    end
  end

  it "never books more body bytes than the allowances plus the last open loan" do
    run_rounds(6)

    total_spent = (0...budget.current_round).sum { |round| budget.round_spent(round) }
    open_loan = budget.outgoing_loan(budget.current_round - 1)
    expect(total_spent).to be <= budget.current_round * allowance + open_loan
  end
end
