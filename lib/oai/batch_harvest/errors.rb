module OAI
  module BatchHarvest
    # Base class for all batch harvesting ledger problems.
    class Error < RuntimeError; end

    # The ledger was asked for a batch that it does not know about.
    class UnknownBatchError < Error; end

    # A transport call failed in a way that is recorded as an independent
    # failed attempt. The original exception is kept as +cause+.
    class TransportError < Error
      attr_reader :dispatch, :cause

      def initialize(message, dispatch: nil, cause: nil)
        super(message)
        @dispatch = dispatch
        @cause = cause
      end
    end

    # The received payload could not be interpreted as an OAI-PMH page.
    class PageParseError < Error; end

    # Raised by a downstream sink or by the operator to stop a batch while the
    # already received page stays fully recorded. This is control flow, not a
    # transport failure: the page is never discarded and the batch can be
    # reopened to deliver only the entries that still lack a receipt.
    class AbortHarvest < Error
      attr_reader :reason

      def initialize(reason = 'harvest aborted by client')
        super(reason)
        @reason = reason
      end
    end

    # A confirmation cannot be attached to any recorded occurrence.
    class UnconfirmedEntryError < Error; end
  end
end
