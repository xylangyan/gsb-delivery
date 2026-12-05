module Kiba
  module Managed
    # The Receipt is the auditable record of one managed run and also the
    # token used to resume cleanup.
    #
    # It only records what actually happened, at the time it happened: which
    # components were entered, which rows were attempted, which destinations
    # acknowledged, where the first failure occurred and what cleanup did.
    class Receipt
      attr_reader :ledger, :events, :entered, :attempted_rows,
        :acknowledged, :cleanup_passes, :first_failure
      attr_accessor :run

      def initialize(ledger, run = nil)
        @ledger = ledger
        @run = run
        @events = []
        @entered = []
        @attempted_rows = []
        @acknowledged = []
        @cleanup_passes = []
        @first_failure = nil
        @status = :running
      end

      def mark_entered(phase, component)
        descriptor = {phase: phase, component: component}
        @entered << descriptor unless @entered.include?(descriptor)
        record(:entered, phase: phase, component: component)
      end

      def record_row(row, destinations)
        entry = {
          index: @attempted_rows.size,
          row: row,
          destinations: destinations.dup
        }
        @attempted_rows << entry
        record(:row_attempted, entry)
        entry
      end

      def mark_acknowledged(component)
        @acknowledged << component unless @acknowledged.include?(component)
        record(:destination_acknowledged, component: component)
      end

      def record_failure(location, error)
        return if @first_failure
        @first_failure = {
          location: location,
          error_class: error.class,
          message: error.message
        }
        @status = :failed
        record(:failure, @first_failure)
      end

      def record_cleanup(results, trigger:)
        pass = {trigger: trigger, results: results}
        @cleanup_passes << pass
        record(:cleanup, pass)
        pass
      end

      def complete!
        @status = :completed unless failed?
      end

      def failed?
        @status == :failed
      end

      def completed?
        @status == :completed
      end

      def status
        @status
      end

      # Tickets that could not be released yet, with the reason each one is
      # still held, listed leaves-first (the order cleanup will attempt them).
      # This is the exact list a later resume pass may act on.
      def held_tickets
        ledger.held_tickets.reverse.map do |ticket|
          {
            key: ticket.key,
            status: ticket.status,
            reason: held_reason(ticket),
            blocked_by: ticket.dependents.find_all(&:held?).map(&:key),
            origins: ticket.origins,
            attempts: ticket.release_attempts,
            last_error: ticket.last_error
          }
        end
      end

      # A resume is only allowed to release the still-held tickets: never to
      # read sources again or re-send tail rows.
      def resumable?
        failed? && ledger.held_tickets.any?
      end

      # Resume cleanup using the run that produced this receipt. Only the
      # still-held tickets are touched; no source reads and no tail rows.
      def resume
        fail "Receipt is not attached to a run" unless @run
        @run.resume_cleanup!
        self
      end

      def to_h
        {
          status: status,
          entered: entered.dup,
          attempted_rows: attempted_rows.dup,
          acknowledged: acknowledged.dup,
          first_failure: first_failure,
          held_tickets: held_tickets,
          cleanup_passes: cleanup_passes.dup
        }
      end

      private

      def held_reason(ticket)
        blockers = ticket.dependents.find_all(&:held?).map(&:key)
        return :blocked_by_dependency if blockers.any?
        ticket.last_error ? :revoker_failed : :not_released
      end

      def record(type, detail)
        @events << {type: type, detail: detail}
      end
    end
  end
end
