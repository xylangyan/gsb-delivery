# frozen_string_literal: true

require "kafka/fetch_receipt"

module Kafka

  # Per-round body-byte ledger for an archive fetch ticket.
  #
  # Each round is granted a fixed amount of response body bytes (the ticket
  # allowance). ruby-kafka sends a separate max_bytes request to every broker,
  # so the sum of what each broker actually returns has to match the ticket.
  #
  # A legitimate first batch may borrow unused allowance from the next round,
  # subject to two hard limits:
  #
  #   * the current round's commitment: its own allowance minus any loan an
  #     earlier round took from it, plus the loan it takes itself, and
  #   * the next round's commitment: the loan may never exceed the next round's
  #     own allowance.
  #
  # At most one request per round is allowed to exceed the round's remaining
  # own allowance ("over-limit" request). Once a borrowing slot has been taken,
  # no second over-limit request may be sent in that round, even if the probe
  # ends up not using the whole loan.
  #
  # Ledger state is keyed by partition, not by broker: when a leader moves,
  # bytes already spent and service opportunities still owed stay with the
  # partition.
  class FetchByteBudget
    class NotEnoughAllowance < Kafka::Error
      attr_reader :key, :upper_bound

      def initialize(key, upper_bound)
        @key = key
        @upper_bound = upper_bound
        super("upper bound #{upper_bound} bytes for #{key.inspect} cannot be " \
          "covered by the current allowance and the permitted loan")
      end
    end

    # Raised when a second request in one round would have to exceed the round's
    # remaining own allowance while the borrowing slot is already taken.
    class BorrowSlotTaken < Kafka::Error
      attr_reader :round, :holder

      def initialize(round, holder)
        @round = round
        @holder = holder
        super("the borrowing slot for round #{round} is already taken by " \
          "#{holder.inspect}; at most one over-limit request is allowed per round")
      end
    end

    attr_reader :round_allowance, :events

    def initialize(round_allowance:)
      raise ArgumentError, "round_allowance must be positive" unless round_allowance.positive?

      @round_allowance = round_allowance
      @round = 0
      # Every receipt gets a unique id so a duplicated fetch of the same
      # segment never overwrites the original receipt.
      @receipts = {}
      @next_receipt_id = 0
      # Borrowing slots taken in each round: round => { key => receipt }. At
      # most one slot exists per round.
      @borrow_slots = Hash.new { |h, round| h[round] = {} }
      # Per-partition accounting that survives leader changes.
      @spent = Hash.new(0)
      @service_counts = Hash.new(0)
      @unserviceable = {}
      # Registration/settlement events, in order, including cross-round events.
      @events = []
    end

    def current_round
      @round
    end

    # Portion of the given round's allowance already pledged to the previous
    # round. An unsettled receipt keeps its whole loan reserved; once the
    # response arrives and part of the loan turns out unused, that part is
    # repaid and the debt shrinks.
    def incoming_loan(round = @round)
      return 0 if round.zero?

      receipts_for(round - 1).sum do |receipt|
        if receipt.active?
          receipt.borrowed_bytes
        else
          receipt.borrowed_used
        end
      end
    end

    # Loan the given round has taken from the round after it.
    def outgoing_loan(round = @round)
      @borrow_slots[round].values.sum(&:borrowed_bytes)
    end

    alias_method :loans_taken_in, :outgoing_loan

    # Total bytes the given round is allowed to reserve: its allowance, minus
    # the debt inherited from the previous round, plus its own outgoing loan.
    def round_ceiling(round = @round)
      @round_allowance - incoming_loan(round) + outgoing_loan(round)
    end

    alias_method :round_commitment, :round_ceiling

    def round_spent(round = @round)
      receipts_for(round).sum(&:paid_bytes)
    end

    def round_reserved(round = @round)
      receipts_for(round).sum(&:reserved_bytes)
    end

    def round_remaining(round = @round)
      round_ceiling(round) - round_reserved(round)
    end

    # Own allowance still bookable in the current round, ignoring any further
    # borrowing. A request whose upper bound fits here never needs a loan.
    def own_remaining
      own_capacity - own_reserved_in(@round)
    end

    def own_capacity(round = @round)
      @round_allowance - incoming_loan(round)
    end

    # Amount the next round has currently promised to the current round.
    def outstanding_loan
      outgoing_loan(@round)
    end

    def spent_for(key)
      @spent[key]
    end

    def service_count_for(key)
      @service_counts[key]
    end

    def unserviceable?(key)
      @unserviceable.key?(key)
    end

    def unserviceable_reasons
      @unserviceable.dup
    end

    def receipt_for(id)
      @receipts[id]
    end

    def receipts_for_round(round)
      receipts_for(round)
    end

    # Registers a request before it is sent. The upper bound is the largest
    # body the server can return for the partition this round; it is readable
    # before the request is registered. Returns a receipt whose reserved bytes
    # are covered by the current allowance and, if necessary, a next-round loan.
    #
    # When the upper bound cannot be covered even with a loan, the partition is
    # recorded as unserviceable and a NotEnoughAllowance error is raised. Other
    # partitions can keep being registered.
    def register_request(key, upper_bound, broker_id:, segment_id: nil, max_bytes: nil)
      upper_bound = validate_bound(upper_bound)
      max_bytes ||= upper_bound

      remaining = own_remaining
      borrowed = 0
      over_limit = false

      if upper_bound > remaining
        # The request has to exceed the round's remaining own allowance. The
        # single over-limit slot is checked first: once taken, no second
        # over-limit request is possible in this round at all.
        ensure_borrow_slot_available!(key)
        over_limit = true
        borrowed = upper_bound - remaining
        # Even as the one allowed over-limit request, the loan must not exceed
        # the next round's own allowance.
        ensure_loan_within_next_round!(key, upper_bound, borrowed)
      end

      receipt = FetchReceipt.new(
        id: @next_receipt_id,
        key: key,
        round: @round,
        broker_id: broker_id,
        segment_id: segment_id,
        max_bytes: max_bytes,
        reserved_bytes: upper_bound,
        borrowed_bytes: borrowed
      )
      @next_receipt_id += 1
      @receipts[receipt.id] = receipt
      @borrow_slots[@round][key] = receipt if over_limit

      @events << {
        event: :register,
        round: @round,
        key: key,
        broker_id: broker_id,
        segment_id: segment_id,
        upper_bound: upper_bound,
        reserved: upper_bound,
        borrowed: borrowed,
        over_limit: over_limit,
      }
      receipt
    end

    # Settles a registered request once the actual body size is known. A
    # response that arrives a round late, or a connection that only delivered
    # part of the body, is settled through the same path with an explicit
    # status so the caller can see paid vs. outstanding bytes. The bytes are
    # always booked against the round in which the request was registered.
    def settle_request(receipt, actual_bytes, status: FetchReceipt::COMPLETE)
      actual_bytes = validate_bound(actual_bytes, label: "actual_bytes")
      known = @receipts[receipt.id]
      raise ArgumentError, "unknown receipt" unless receipt.equal?(known)
      raise ArgumentError, "actual body exceeds reserved bytes" if actual_bytes > receipt.reserved_bytes

      receipt.settle(actual_bytes, status: status)
      @spent[receipt.key] += actual_bytes

      if status == FetchReceipt::COMPLETE
        @service_counts[receipt.key] += 1
      end

      @events << {
        event: :settle,
        round: receipt.round,
        settled_in: @round,
        key: receipt.key,
        broker_id: receipt.broker_id,
        segment_id: receipt.segment_id,
        paid: actual_bytes,
        status: status,
        outstanding: receipt.outstanding_bytes,
        repaid: receipt.borrowed_repaid,
      }
      receipt
    end

    # Marks a request as failed without paying any body bytes. A borrowing slot
    # taken for a probe stays consumed for the round: no second over-limit
    # request may follow it.
    def fail_request(receipt)
      receipt.settle(0, status: FetchReceipt::FAILED)
      @events << {
        event: :fail,
        round: receipt.round,
        settled_in: @round,
        key: receipt.key,
        broker_id: receipt.broker_id,
        segment_id: receipt.segment_id,
      }
      receipt
    end

    # A duplicated fetch of the same batch still occupies the link: it is
    # registered and settled like any other request, on top of the original.
    def register_duplicate(key, upper_bound, broker_id:, segment_id:, max_bytes: nil)
      register_request(key, upper_bound, broker_id: broker_id, segment_id: segment_id, max_bytes: max_bytes)
    end

    # Closes the current round and moves to the next one. Pending receipts
    # (e.g. an async response that has not arrived yet) stay booked against the
    # round that registered them and can be settled after the advance.
    def advance_round
      @round += 1
      self
    end

    def round_report(round = @round)
      receipts = receipts_for(round)
      {
        round: round,
        allowance: @round_allowance,
        incoming_loan: incoming_loan(round),
        borrowed: outgoing_loan(round),
        reserved: receipts.sum(&:reserved_bytes),
        spent: receipts.sum(&:paid_bytes),
        repaid: receipts.sum(&:borrowed_repaid),
        ceiling: round_ceiling(round),
        within_commitment: round_spent(round) <= round_ceiling(round),
      }
    end

    def reports
      (0..@round).map { |round| round_report(round) }
    end

    private

    def validate_bound(value, label: "upper_bound")
      value = Integer(value)
      raise ArgumentError, "#{label} must be non-negative" if value.negative?

      value
    end

    def ensure_borrow_slot_available!(key)
      return unless @borrow_slots[@round].any?

      holder = @borrow_slots[@round].keys.first
      raise BorrowSlotTaken.new(@round, holder)
    end

    def ensure_loan_within_next_round!(key, upper_bound, borrowed)
      return if borrowed <= @round_allowance

      mark_unserviceable!(key, upper_bound, :upper_bound_exceeds_available_allowance)
    end

    def mark_unserviceable!(key, upper_bound, reason)
      @unserviceable[key] = {
        round: @round,
        upper_bound: upper_bound,
        ceiling: round_ceiling,
        reason: reason,
      }
      raise NotEnoughAllowance.new(key, upper_bound)
    end

    def own_reserved_in(round)
      receipts_for(round).sum { |receipt| receipt.reserved_bytes - receipt.borrowed_bytes }
    end

    def receipts_for(round)
      @receipts.each_value.select { |receipt| receipt.round == round }
    end
  end
end
