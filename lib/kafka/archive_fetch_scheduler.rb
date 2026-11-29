# frozen_string_literal: true

require "kafka/fetch_byte_budget"

module Kafka

  # Drives archive fetch rounds on top of a FetchByteBudget.
  #
  # The scheduler talks to local broker doubles. Every fetch is two-phase:
  #
  #   1. #reserve reads the server-issued upper bound for the partition's next
  #      segment and registers the request against the budget before anything
  #      is sent;
  #   2. #receive (or #receive_partial) settles the receipt once the actual
  #      body is known, possibly one or more rounds later.
  #
  # Partition state (spent bytes, owed service opportunities) lives in the
  # budget and is keyed by partition, so moving a leader to another broker does
  # not reset any accounting.
  class ArchiveFetchScheduler
    BlockedPartition = Struct.new(:key, :round, :reason, :upper_bound, keyword_init: true)

    attr_reader :blocked

    def initialize(budget:, brokers:)
      @budget = budget
      @brokers = brokers
      @leaders = {}
      @next_segment = Hash.new(0)
      @deliveries = Hash.new { |hash, key| hash[key] = [] }
      @blocked = []
    end

    def set_leader(key, broker_id)
      raise ArgumentError, "unknown broker #{broker_id.inspect}" unless @brokers.key?(broker_id)

      @leaders[key] = broker_id
    end

    alias_method :move_leader, :set_leader

    def leader_id_for(key)
      @leaders.fetch(key)
    end

    def broker_for(key)
      @brokers.fetch(leader_id_for(key))
    end

    def current_round
      @budget.current_round
    end

    # Reads the upper bound from the partition's current leader and registers
    # the request against the current round's budget. The upper bound is
    # visible before registration, but the actual body size is not. The broker
    # records the max_bytes request at this point, before any body is read.
    #
    # Pass +max_bytes+ to reserve less than the server-issued upper bound,
    # e.g. when retrying the unread remainder of a partial response.
    def reserve(key, segment_id: nil, max_bytes: nil)
      segment_id ||= @next_segment[key]
      broker = broker_for(key)
      server_bound = broker.upper_bound_for(key, segment_id)
      upper_bound = max_bytes || server_bound
      if upper_bound > server_bound
        raise ArgumentError,
          "max_bytes #{upper_bound} exceeds the server upper bound #{server_bound}"
      end

      receipt = @budget.register_request(
        key,
        upper_bound,
        broker_id: broker.id,
        segment_id: segment_id,
        max_bytes: upper_bound
      )
      broker.record_request(@budget.current_round, key, segment_id, upper_bound)
      receipt
    end

    # Reserves the still-unread remainder of a partial response against the
    # same segment. The receipt says which bytes are already paid for and
    # which ones still need a reservation.
    def reserve_remainder(receipt)
      reserve(receipt.key, segment_id: receipt.segment_id, max_bytes: receipt.outstanding_bytes)
    end

    # Like #reserve, but when the upper bound cannot be covered even with a
    # loan, or the round's borrowing slot is already taken, records the
    # partition as blocked for this round and returns nil so other partitions
    # can keep being scheduled.
    def attempt_reserve(key, segment_id: nil)
      reserve(key, segment_id: segment_id)
    rescue FetchByteBudget::NotEnoughAllowance => error
      reason = @budget.unserviceable_reasons.fetch(key)
      @blocked << BlockedPartition.new(
        key: key,
        round: @budget.current_round,
        reason: reason.fetch(:reason),
        upper_bound: error.upper_bound
      )
      nil
    rescue FetchByteBudget::BorrowSlotTaken
      segment_id ||= @next_segment[key]
      @blocked << BlockedPartition.new(
        key: key,
        round: @budget.current_round,
        reason: :borrow_slot_taken,
        upper_bound: broker_for(key).upper_bound_for(key, segment_id)
      )
      nil
    end

    # Completes a request. Works for same-round responses and for async
    # responses that only arrive a round later: bytes are always booked
    # against the round in which the receipt was registered.
    def receive(receipt)
      broker = @brokers.fetch(receipt.broker_id)
      actual_bytes = broker.deliver(
        receipt.key,
        receipt.segment_id,
        receipt.max_bytes,
        request_round: receipt.round,
        delivery_round: @budget.current_round
      )
      @budget.settle_request(receipt, actual_bytes)
      record_delivery(receipt) if receipt.complete?
      receipt
    end

    # Settles a connection that dropped after only part of the body was read.
    # The receipt exposes how many bytes are already paid for and how many
    # still need a reservation on retry.
    def receive_partial(receipt, bytes_read)
      broker = @brokers.fetch(receipt.broker_id)
      actual_bytes = broker.deliver_partial(
        receipt.key,
        receipt.segment_id,
        receipt.max_bytes,
        bytes_read,
        request_round: receipt.round,
        delivery_round: @budget.current_round
      )
      @budget.settle_request(receipt, actual_bytes, status: FetchReceipt::PARTIAL)
      receipt
    end

    def deliveries_for(key)
      @deliveries[key].dup
    end

    def served?(key)
      @deliveries[key].any?
    end

    # Round in which the request that delivered the first usable segment was
    # registered.
    def first_service_round(key)
      delivery = @deliveries[key].first
      delivery && delivery.fetch(:round)
    end

    def served_within?(key, rounds)
      round = first_service_round(key)
      !round.nil? && round < rounds
    end

    # Summary of whether each named partition received a first-batch
    # opportunity within the given number of rounds. A partition that could
    # not be served gets the concrete reasons recorded while scheduling, so
    # the caller can report the actual blocker instead of guessing.
    def service_opportunity_report(keys, within:)
      keys.each_with_object({}) do |key, report|
        round = first_service_round(key)
        if !round.nil? && round < within
          report[key] = { status: :served, round: round }
        else
          report[key] = {
            status: :waiting,
            reasons: @blocked.select { |entry| entry.key == key }.map(&:reason).uniq,
          }
        end
      end
    end

    def advance_round
      @budget.advance_round
    end

    private

    def record_delivery(receipt)
      @deliveries[receipt.key] << {
        segment_id: receipt.segment_id,
        round: receipt.round,
        delivered_round: @budget.current_round,
        broker_id: receipt.broker_id,
        bytes: receipt.paid_bytes,
      }
      @next_segment[receipt.key] = receipt.segment_id + 1
    end
  end
end
