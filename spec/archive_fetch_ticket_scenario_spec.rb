# frozen_string_literal: true

require "kafka"
require_relative "local_broker"

KIB = 1024 unless defined?(KIB)

# End-to-end archive ticket scenario driven through two local broker doubles.
#
# The ticket grants 240 KiB of response body per round.
#
#   * P always has 32 KiB batches.
#   * Q's first batch is 280 KiB, known from the compressed-size list.
#   * R's first batch only has a known upper bound (260 KiB); its actual body
#     (200 KiB) is only revealed when the response returns one round late.
#
# Q's leader moves from broker 1 to broker 2 in the second round. A duplicate
# fetch of P's batch in the third round still occupies the link.
RSpec.describe "archive fetch ticket (P/Q/R over three rounds)" do
  let(:broker_one) { LocalBroker.new(:broker_1) }
  let(:broker_two) { LocalBroker.new(:broker_2) }
  let(:budget) { Kafka::FetchByteBudget.new(round_allowance: 240 * KIB) }
  let(:scheduler) do
    Kafka::ArchiveFetchScheduler.new(
      budget: budget,
      brokers: { broker_1: broker_one, broker_2: broker_two }
    )
  end

  before do
    # P: a steady 32 KiB batch every round, initially led by broker 1.
    3.times { |segment| broker_one.load_segment(:P, segment, actual_bytes: 32 * KIB) }
    scheduler.set_leader(:P, :broker_1)

    # Q: a known 280 KiB first batch plus small follow-ups. It starts on
    # broker 1 and its leader moves to broker 2 in round 1.
    broker_one.load_segment(:Q, 0, actual_bytes: 280 * KIB)
    broker_two.load_segment(:Q, 0, actual_bytes: 280 * KIB)
    broker_two.load_segment(:Q, 1, actual_bytes: 24 * KIB)
    scheduler.set_leader(:Q, :broker_1)

    # R: only the upper bound of the first batch is known up front; the actual
    # body stays hidden until delivery.
    broker_two.load_segment(:R, 0, actual_bytes: 200 * KIB, upper_bound: 260 * KIB)
    broker_two.load_segment(:R, 1, actual_bytes: 24 * KIB)
    scheduler.set_leader(:R, :broker_2)
  end

  it "reconciles requests, body bytes, loans and service across three rounds" do
    # Round 0: P fits the own allowance; R's probe needs the borrowing slot and
    # its response is held back until round 1.
    p0 = scheduler.reserve(:P)
    expect(p0.borrowed_bytes).to eq(0)
    scheduler.receive(p0)

    r_probe = scheduler.reserve(:R)
    expect(r_probe.reserved_bytes).to eq(260 * KIB)
    expect(r_probe.borrowed_bytes).to eq(52 * KIB)
    expect(budget.round_ceiling(0)).to eq(292 * KIB)

    # Q cannot also over-run the round: the single slot is taken by R's probe.
    expect(scheduler.attempt_reserve(:Q)).to be_nil
    expect(scheduler.blocked.first.reason).to eq(:borrow_slot_taken)
    expect(broker_one.requests.map(&:key)).not_to include(:Q)

    scheduler.advance_round

    # Round 1: R's late probe arrives first. Its 200 KiB body is booked to
    # round 0 and the unused 52 KiB loan is repaid.
    expect(budget.incoming_loan(1)).to eq(52 * KIB)
    scheduler.receive(r_probe)
    expect(r_probe.paid_bytes).to eq(200 * KIB)
    expect(r_probe.borrowed_used).to eq(0)
    expect(r_probe.borrowed_repaid).to eq(52 * KIB)
    expect(budget.incoming_loan(1)).to eq(0)
    expect(budget.round_spent(0)).to eq(232 * KIB)

    p1 = scheduler.reserve(:P)
    scheduler.receive(p1)

    # Q's leader swaps to broker 2 before its oversized first batch is served.
    scheduler.move_leader(:Q, :broker_2)
    expect(scheduler.leader_id_for(:Q)).to eq(:broker_2)

    q0 = scheduler.reserve(:Q)
    expect(q0.broker_id).to eq(:broker_2)
    expect(q0.borrowed_bytes).to eq(72 * KIB)
    scheduler.receive(q0)

    expect(budget.round_spent(1)).to eq(312 * KIB)
    expect(budget.round_report(1).fetch(:within_commitment)).to eq(true)

    scheduler.advance_round

    # Round 2: the 72 KiB loan reduces this round's own capacity to 168 KiB.
    expect(budget.incoming_loan(2)).to eq(72 * KIB)
    expect(budget.own_capacity(2)).to eq(168 * KIB)

    p2 = scheduler.reserve(:P)
    scheduler.receive(p2)

    # A repeated fetch of the same P batch still occupies the link.
    p2_duplicate = scheduler.reserve(:P, segment_id: 2)
    scheduler.receive(p2_duplicate)

    q1 = scheduler.reserve(:Q)
    expect(q1.segment_id).to eq(1)
    scheduler.receive(q1)

    r1 = scheduler.reserve(:R)
    expect(r1.segment_id).to eq(1)
    scheduler.receive(r1)

    expect(budget.round_spent(2)).to eq(112 * KIB)
    expect(budget.round_spent(2)).to be <= budget.round_ceiling(2)

    # Every named partition got a first-batch opportunity within three rounds.
    expect(scheduler.served_within?(:P, 3)).to eq(true)
    expect(scheduler.served_within?(:Q, 3)).to eq(true)
    expect(scheduler.served_within?(:R, 3)).to eq(true)
    expect(scheduler.first_service_round(:P)).to eq(0)
    expect(scheduler.first_service_round(:Q)).to eq(1)
    expect(scheduler.first_service_round(:R)).to eq(0)

    # Partition-keyed accounting survives Q's leader move.
    expect(budget.spent_for(:Q)).to eq(304 * KIB)
    expect(budget.service_count_for(:Q)).to eq(2)
    expect(budget.spent_for(:R)).to eq(224 * KIB)
    expect(budget.spent_for(:P)).to eq(128 * KIB)

    # Broker request totals per registration round vs. body bytes actually
    # delivered in each round: late bodies show up in the delivery view but
    # stay booked to the registering round in the budget.
    expect(broker_one.requested_bytes_for(0)).to eq(32 * KIB)
    expect(broker_two.requested_bytes_for(0)).to eq(260 * KIB)
    expect(broker_one.requested_bytes_for(1)).to eq(32 * KIB)
    expect(broker_two.requested_bytes_for(1)).to eq(280 * KIB)
    expect(broker_one.requested_bytes_for(2)).to eq(64 * KIB)
    expect(broker_two.requested_bytes_for(2)).to eq(48 * KIB)

    expect(broker_one.delivered_bytes_for(0)).to eq(32 * KIB)
    expect(broker_two.delivered_bytes_for(0)).to eq(0)
    expect(broker_one.delivered_bytes_for(1)).to eq(32 * KIB)
    expect(broker_two.delivered_bytes_for(1)).to eq(480 * KIB)
    expect(broker_one.delivered_bytes_for(2)).to eq(64 * KIB)
    expect(broker_two.delivered_bytes_for(2)).to eq(48 * KIB)

    # The cross-round settle is visible as an explicit event.
    late_settle = budget.events.find do |event|
      event[:event] == :settle && event[:round] == 0 && event[:settled_in] == 1
    end
    expect(late_settle.fetch(:key)).to eq(:R)
    expect(late_settle.fetch(:paid)).to eq(200 * KIB)

    reports = budget.reports
    expect(reports.map { |r| r.fetch(:round) }).to eq([0, 1, 2])
    expect(reports.all? { |r| r.fetch(:within_commitment) }).to eq(true)
    expect(reports[0].fetch(:repaid)).to eq(52 * KIB)
    expect(reports[1].fetch(:borrowed)).to eq(72 * KIB)
    expect(reports[2].fetch(:incoming_loan)).to eq(72 * KIB)
  end
end
