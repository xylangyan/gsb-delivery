# frozen_string_literal: true

module AASM
  module Workflow
    # A finite pool of tickets and signature slips. Both are acquired and
    # returned through receipts. Nothing here invents a return: a release
    # without the exact held receipt raises instead of raising the balance.
    class Ledger
      class Error < AASM::Workflow::Error; end
      class DoubleClaimError < Error; end
      class InvalidReceiptError < Error; end
      class NoTicketsError < Error; end
      class SlipError < Error; end

      Receipt = Struct.new(:id, :action_id, :owner, :status, keyword_init: true) do
        def held?
          status == :held
        end

        def released?
          status == :released
        end

        def to_h
          super.merge(held: held?)
        end
      end

      Slip = Struct.new(:id, :kind, :source_action_id, :status, keyword_init: true) do
        def available?
          status == :available
        end

        def consumed?
          status == :consumed
        end

        def to_h
          super.merge(available: available?)
        end
      end

      attr_reader :tickets, :recorder

      def initialize(tickets: 0, slips: {}, recorder: nil)
        @tickets = Integer(tickets)
        raise Error, "ticket count must be non-negative" if @tickets.negative?

        @recorder = recorder
        @receipts = {}
        @receipt_by_action = {}
        @slips = {}
        @slip_by_action = {}
        @stock = Hash.new(0)
        @consumed_by_action = {}
        @serial = 0

        slips.each_pair do |kind, count|
          amount = Integer(count)
          raise Error, "slip count must be non-negative" if amount.negative?
          amount.times { add_slip(kind.to_sym, source_action_id: nil) }
        end
      end

      # The ledger belongs to one world; attach it to that world's recorder.
      def attach(recorder)
        @recorder = recorder
        self
      end

      def initialize_copy(other)
        super
        @receipts = other.receipts.transform_values(&:dup)
        @receipt_by_action = other.receipt_by_action.dup
        @slips = other.slips.transform_values(&:dup)
        @slip_by_action = other.slip_by_action.dup
        @stock = other.stock.dup
        @consumed_by_action = other.consumed_by_action.dup
        @recorder = nil
      end

      def ticket_available?
        @tickets.positive?
      end

      def held_ticket_owners
        @receipts.values.select(&:held?).map(&:owner).sort
      end

      def available_slip_kinds
        @slips.values.select(&:available?).map(&:kind).sort
      end

      def receipt_for(action_id)
        @receipts[@receipt_by_action[action_id.to_s]]
      end

      def held_receipt(id)
        @receipts[id.to_s]
      end

      def held_receipts(owner: nil)
        @receipts.values.select { |receipt| receipt.held? && (owner.nil? || receipt.owner.to_s == owner.to_s) }
      end

      def claim_ticket(action_id:, owner:)
        key = action_id.to_s
        if @receipt_by_action.key?(key)
          raise DoubleClaimError, "action #{key.inspect} already claimed a ticket; one action cannot be charged twice"
        end
        raise NoTicketsError, "no tickets left for action #{key.inspect}" unless ticket_available?

        @tickets -= 1
        receipt = Receipt.new(id: next_id('T'), action_id: key, owner: owner.to_s, status: :held)
        @receipts[receipt.id] = receipt
        @receipt_by_action[key] = receipt.id
        log(:claim_ticket, action: key, owner: receipt.owner, receipt: receipt.id, remaining: @tickets)
        receipt
      end

      def release_ticket(receipt, to: nil)
        record = find_receipt(receipt)
        raise InvalidReceiptError, "release requires the held ticket receipt" unless record&.held?

        if to
          record.owner = to.to_s
          log(:transfer_ticket, action: record.action_id, receipt: record.id, to: record.owner, remaining: @tickets)
        else
          record.status = :released
          @tickets += 1
          log(:release_ticket, action: record.action_id, receipt: record.id, remaining: @tickets)
        end
        record
      end

      def issue_slip(kind:, source_action_id:, once: true)
        kind = kind.to_sym
        key = source_action_id.to_s
        if once && @slip_by_action.key?([kind, key])
          raise SlipError, "action #{key.inspect} already issued a #{kind.inspect} slip"
        end

        slip = add_slip(kind, source_action_id: key)
        @slip_by_action[[kind, key]] = slip.id
        log(:issue_slip, action: key, kind: kind, slip: slip.id, available: @stock[kind])
        slip
      end

      def available_slips(kind, source_action_id: nil)
        @slips.values.select do |slip|
          slip.kind == kind.to_sym && slip.available? &&
            (source_action_id.nil? || slip.source_action_id == source_action_id.to_s)
        end
      end

      def slip_available?(kind, source_action_id: nil)
        available_slips(kind, source_action_id: source_action_id).any?
      end

      def consume_slip(kind, action_id:, source_action_id: nil)
        key = action_id.to_s
        raise SlipError, "action #{key.inspect} already consumed a slip" if @consumed_by_action.key?(key)

        slip = available_slips(kind, source_action_id: source_action_id).first
        raise SlipError, "no available #{kind.inspect} slip for action #{key.inspect}" unless slip

        slip.status = :consumed
        @stock[slip.kind] -= 1
        @consumed_by_action[key] = slip.id
        log(:consume_slip, action: key, kind: slip.kind, source_action: slip.source_action_id,
                           slip: slip.id, available: @stock[slip.kind])
        slip
      end

      def consumed_by?(action_id)
        @consumed_by_action.key?(action_id.to_s)
      end

      def snapshot
        {
          tickets: @tickets,
          receipts: @receipts.values.sort_by(&:id).map(&:to_h),
          slips: @slips.values.sort_by(&:id).map(&:to_h),
          claims: @receipt_by_action.sort.to_h,
          consumed: @consumed_by_action.sort.to_h
        }
      end

      # Receipt ids are deliberately part of the key: a callback must present
      # the real receipt when returning a ticket, so two worlds that hold the
      # same number of tickets but different receipts are not equivalent.
      def signature
        [
          @tickets,
          @receipts.values.sort_by(&:id).map { |receipt| [receipt.id, receipt.action_id, receipt.owner, receipt.status] },
          @slips.values.sort_by(&:id).map { |slip| [slip.id, slip.kind, slip.source_action_id, slip.status] },
          @receipt_by_action.sort,
          @consumed_by_action.sort
        ]
      end

      def canonical
        signature
      end

      protected

      attr_reader :receipts, :receipt_by_action, :slips, :slip_by_action, :stock, :consumed_by_action

      private

      def add_slip(kind, source_action_id:)
        slip = Slip.new(id: next_id('S'), kind: kind.to_sym, source_action_id: source_action_id, status: :available)
        @slips[slip.id] = slip
        @stock[slip.kind] += 1
        slip
      end

      def find_receipt(receipt_or_id)
        id = receipt_or_id.respond_to?(:id) ? receipt_or_id.id : receipt_or_id.to_s
        @receipts[id]
      end

      def next_id(prefix)
        @serial += 1
        "#{prefix}#{@serial}"
      end

      def log(operation, **details)
        @recorder&.ledger(operation, action_id: details[:action], **details)
      end
    end
  end
end
