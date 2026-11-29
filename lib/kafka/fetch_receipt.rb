# frozen_string_literal: true

module Kafka

  # Receipt for a single fetch request registered against a FetchByteBudget.
  #
  # The bytes reserved when the request is registered are not the same as the
  # bytes actually paid for when the response comes back. A response may be
  # delayed by a round, cut short by a dropped connection, or fetched twice
  # (duplicates still occupy the link). The receipt keeps both numbers visible
  # so callers can tell which bytes are already paid for and which ones still
  # need a reservation.
  class FetchReceipt
    PENDING = :pending
    PARTIAL = :partial
    COMPLETE = :complete
    FAILED = :failed

    attr_reader :id, :key, :round, :broker_id, :segment_id, :max_bytes,
      :reserved_bytes, :borrowed_bytes
    attr_accessor :paid_bytes, :status

    def initialize(id:, key:, round:, broker_id:, max_bytes:, reserved_bytes:,
      borrowed_bytes: 0, segment_id: nil, status: PENDING)
      @id = id
      @key = key
      @round = round
      @broker_id = broker_id
      @segment_id = segment_id
      @max_bytes = max_bytes
      @reserved_bytes = reserved_bytes
      @borrowed_bytes = borrowed_bytes
      @paid_bytes = 0
      @status = status
    end

    # Bytes still earmarked for this request but not yet paid for. A retry of a
    # partial read only needs to reserve this remainder.
    def outstanding_bytes
      [reserved_bytes - paid_bytes, 0].max
    end

    # Portion of the next-round loan that the actual body ended up using.
    def borrowed_used
      primary = reserved_bytes - borrowed_bytes
      [paid_bytes - primary, 0].max
    end

    # Portion of the loan that the actual body did not need and is paid back to
    # the next round when the receipt is settled. While the request is still
    # pending or partial nothing is repaid yet: the whole loan stays reserved.
    def borrowed_repaid
      return 0 if active?

      borrowed_bytes - borrowed_used
    end

    def settle(paid_bytes, status: COMPLETE)
      @paid_bytes = paid_bytes
      @status = status
    end

    def pending?
      status == PENDING
    end

    def partial?
      status == PARTIAL
    end

    def complete?
      status == COMPLETE
    end

    def failed?
      status == FAILED
    end

    def active?
      pending? || partial?
    end
  end
end
