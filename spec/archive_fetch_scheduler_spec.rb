# frozen_string_literal: true

require "kafka"
require_relative "local_broker"

KIB = 1024 unless defined?(KIB)

RSpec.describe Kafka::ArchiveFetchScheduler do
  let(:broker_one) { LocalBroker.new(:broker_1) }
  let(:broker_two) { LocalBroker.new(:broker_2) }
  let(:budget) { Kafka::FetchByteBudget.new(round_allowance: 240 * KIB) }
  let(:scheduler) do
    described_class.new(budget: budget, brokers: { broker_1: broker_one, broker_2: broker_two })
  end

  describe "leader movement" do
    it "keeps spent bytes and service counts on the partition, not the broker" do
      broker_one.load_segment(:q, 0, actual_bytes: 280 * KIB)
      broker_two.load_segment(:q, 1, actual_bytes: 24 * KIB)
      scheduler.set_leader(:q, :broker_1)

      receipt = scheduler.reserve(:q)
      scheduler.receive(receipt)

      expect(budget.spent_for(:q)).to eq(280 * KIB)
      expect(budget.service_count_for(:q)).to eq(1)

      scheduler.advance_round
      scheduler.move_leader(:q, :broker_2)
      expect(scheduler.leader_id_for(:q)).to eq(:broker_2)
      expect(budget.spent_for(:q)).to eq(280 * KIB)
      expect(budget.service_count_for(:q)).to eq(1)

      next_receipt = scheduler.reserve(:q)
      expect(next_receipt.broker_id).to eq(:broker_2)
      scheduler.receive(next_receipt)
      expect(budget.spent_for(:q)).to eq(304 * KIB)
      expect(budget.service_count_for(:q)).to eq(2)
    end
  end

  describe "a response one round late" do
    it "books the body to the registering round and records both rounds" do
      broker_one.load_segment(:r, 0, actual_bytes: 210 * KIB, upper_bound: 260 * KIB)
      scheduler.set_leader(:r, :broker_1)

      receipt = scheduler.reserve(:r)
      expect(receipt.round).to eq(0)

      scheduler.advance_round
      expect(budget.round_spent(0)).to eq(0)

      scheduler.receive(receipt)

      expect(budget.round_spent(0)).to eq(210 * KIB)
      expect(budget.round_spent(1)).to eq(0)
      delivery = scheduler.deliveries_for(:r).first
      expect(delivery.fetch(:round)).to eq(0)
      expect(delivery.fetch(:delivered_round)).to eq(1)
      expect(scheduler.first_service_round(:r)).to eq(0)
    end
  end

  describe "a connection dropping mid-body" do
    it "shows which bytes are paid and which still need a reservation" do
      broker_one.load_segment(:q, 0, actual_bytes: 280 * KIB)
      scheduler.set_leader(:q, :broker_1)

      receipt = scheduler.reserve(:q)
      scheduler.receive_partial(receipt, 100 * KIB)

      expect(receipt).to be_partial
      expect(receipt.paid_bytes).to eq(100 * KIB)
      expect(receipt.outstanding_bytes).to eq(180 * KIB)
      expect(budget.service_count_for(:q)).to eq(0)

      scheduler.advance_round
      retry_receipt = scheduler.reserve_remainder(receipt)
      expect(retry_receipt.reserved_bytes).to eq(180 * KIB)
      scheduler.receive(retry_receipt)

      expect(budget.spent_for(:q)).to eq(280 * KIB)
      expect(budget.service_count_for(:q)).to eq(1)
      expect(scheduler.served?(:q)).to eq(true)
    end
  end

  describe "fetching the same batch twice" do
    it "charges both fetches against the link" do
      broker_one.load_segment(:q, 0, actual_bytes: 280 * KIB)
      scheduler.set_leader(:q, :broker_1)

      first = scheduler.reserve(:q)
      scheduler.receive(first)
      scheduler.advance_round

      duplicate = scheduler.reserve(:q, segment_id: 0)
      scheduler.receive(duplicate)

      expect(budget.spent_for(:q)).to eq(560 * KIB)
      expect(broker_one.requests.size).to eq(2)
      expect(broker_one.requests.map(&:segment_id)).to eq([0, 0])
      expect(budget.service_count_for(:q)).to eq(2)
    end
  end

  describe "an upper bound that cannot be covered" do
    it "lists the partition as unserviceable and keeps serving others" do
      broker_one.load_segment(:huge, 0, actual_bytes: 481 * KIB, upper_bound: 481 * KIB)
      broker_two.load_segment(:p, 0, actual_bytes: 32 * KIB)
      scheduler.set_leader(:huge, :broker_1)
      scheduler.set_leader(:p, :broker_2)

      blocked = scheduler.attempt_reserve(:huge)
      expect(blocked).to be_nil
      expect(scheduler.blocked.first.reason).to eq(:upper_bound_exceeds_available_allowance)
      expect(budget.unserviceable?(:huge)).to eq(true)

      receipt = scheduler.reserve(:p)
      scheduler.receive(receipt)
      expect(budget.spent_for(:p)).to eq(32 * KIB)
    end
  end

  describe "the single over-limit slot" do
    it "blocks a second over-limit request in the same round but not the next round" do
      broker_one.load_segment(:q, 0, actual_bytes: 280 * KIB)
      broker_two.load_segment(:r, 0, actual_bytes: 210 * KIB, upper_bound: 260 * KIB)
      scheduler.set_leader(:q, :broker_1)
      scheduler.set_leader(:r, :broker_2)

      q_receipt = scheduler.reserve(:q)
      scheduler.receive(q_receipt)

      blocked = scheduler.attempt_reserve(:r)
      expect(blocked).to be_nil
      expect(scheduler.blocked.first.reason).to eq(:borrow_slot_taken)
      expect(broker_two.requests).to be_empty

      scheduler.advance_round
      r_receipt = scheduler.reserve(:r)
      expect(r_receipt.borrowed_bytes).to be > 0
      scheduler.receive(r_receipt)
      expect(scheduler.served?(:r)).to eq(true)
    end
  end

  describe "#service_opportunity_report" do
    it "reports the concrete blocker when no plan can serve a partition in time" do
      # The first batch needs more than two rounds' allowances combined.
      broker_one.load_segment(:stuck, 0, actual_bytes: 600 * KIB, upper_bound: 600 * KIB)
      3.times { |segment| broker_two.load_segment(:p, segment, actual_bytes: 32 * KIB) }
      scheduler.set_leader(:stuck, :broker_1)
      scheduler.set_leader(:p, :broker_2)

      3.times do
        expect(scheduler.attempt_reserve(:stuck)).to be_nil
        p_receipt = scheduler.reserve(:p)
        scheduler.receive(p_receipt)
        scheduler.advance_round
      end

      report = scheduler.service_opportunity_report([:stuck, :p], within: 3)

      expect(report.fetch(:stuck).fetch(:status)).to eq(:waiting)
      expect(report.fetch(:stuck).fetch(:reasons))
        .to include(:upper_bound_exceeds_available_allowance)
      expect(report.fetch(:p).fetch(:status)).to eq(:served)
      expect(budget.unserviceable_reasons.fetch(:stuck).fetch(:upper_bound)).to eq(600 * KIB)
    end
  end
end
