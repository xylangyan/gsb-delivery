require "kiba/managed/ledger"
require "kiba/managed/receipt"

module Kiba
  module Managed
    # A Run is the per-execution registry handle. While a managed run is
    # active it is exposed through Run.current, so pre_process blocks and
    # component constructors can register the resources they actually
    # acquire, even if a later constructor raises.
    class Run
      THREAD_KEY = :kiba_managed_run

      attr_reader :ledger, :receipt, :current_origin

      def self.current
        Thread.current[THREAD_KEY]
      end

      def self.activate!(run)
        Thread.current[THREAD_KEY] = run
      end

      def self.deactivate!
        Thread.current[THREAD_KEY] = nil
      end

      def initialize
        @ledger = Ledger.new
        @receipt = Receipt.new(@ledger, self)
        @current_origin = nil
      end

      # Runs a block tagged with the component currently being constructed or
      # executed, so resources registered inside know where they came from.
      def with_origin(phase:, component:)
        previous = @current_origin
        @current_origin = {phase: phase, component: component}
        yield
      ensure
        @current_origin = previous
      end

      def mark_entered(phase, component)
        @receipt.mark_entered(phase, component)
      end

      # Registration entry point used by components. Resources registered here
      # survive a later construction failure and remain releasable.
      def register(key, revoker = nil, depends_on: nil, origin: nil)
        @ledger.register(
          key,
          revoker,
          origin: origin || @current_origin,
          depends_on: depends_on
        )
      end

      def record_row_attempt(row, destinations)
        @receipt.record_row(row, destinations)
      end

      def acknowledge(component)
        @receipt.mark_acknowledged(component)
      end

      def fail!(error, location)
        @receipt.record_failure(location, error)
      end

      def failed?
        @receipt.failed?
      end

      # Release every still-held ticket and append the outcome to the receipt.
      # Only ticket revokers are invoked here: sources are never read again
      # and the tail-writing destination close is never called as a remedy.
      def cleanup!(trigger)
        results = @ledger.release_pending!
        @receipt.record_cleanup(results, trigger: trigger)
        results
      end

      # A later pass may only continue releasing the still-held tickets of a
      # failed run. It never re-reads sources and never re-sends tail rows.
      # Returns the release results (an empty array when nothing is held).
      def resume_cleanup!
        fail "Only a failed run can be resumed" unless failed?
        return [] if @ledger.held_tickets.empty?
        cleanup!(:resume)
      end

      def held_tickets
        @ledger.held_tickets
      end

      def complete!
        @receipt.complete!
      end
    end
  end
end
