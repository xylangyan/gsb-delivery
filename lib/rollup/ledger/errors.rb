class Rollup
  module Ledger
    class LedgerError < StandardError; end

    class InvalidSignature < LedgerError; end

    class DuplicateReceipt < LedgerError; end

    class TicketNotFound < LedgerError
      attr_reader :ticket_id

      def initialize(ticket_id)
        @ticket_id = ticket_id
        super("Unknown real ticket: #{ticket_id.inspect}")
      end
    end

    class ReceiptNotFound < LedgerError
      attr_reader :receipt_id

      def initialize(receipt_id)
        @receipt_id = receipt_id
        super("Unknown signed receipt: #{receipt_id.inspect}")
      end
    end

    class ConflictError < LedgerError
      attr_reader :conflicts

      def initialize(conflicts)
        @conflicts = conflicts
        messages = conflicts.map(&:message).join("; ")
        super("No common explanation for day ledger: #{messages}")
      end
    end

    class WritebackError < LedgerError; end

    class PublishError < LedgerError; end
  end
end
