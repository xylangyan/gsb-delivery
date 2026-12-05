require "kiba/managed/resource_ticket"

module Kiba
  module Managed
    # The Ledger owns every ResourceTicket acquired during a single managed
    # run. It deduplicates references to a shared resource on the ticket key,
    # maintains the dependency graph between tickets and runs the
    # dependency-aware release passes used for cleanup.
    class Ledger
      def initialize
        @tickets = {}
        @order = []
      end

      # Register a resource that has actually been acquired.
      #
      # key        - unique identifier of the physical resource. Registering the
      #              same key again only records another reference and never
      #              creates a second ticket (one resource = one vote).
      # revoker    - callable releasing the resource; rescued on failure.
      # origin     - component/phase that acquired the resource.
      # depends_on - keys of tickets this resource relies on. Those parents
      #              cannot be released while this ticket is still held.
      def register(key, revoker = nil, origin: nil, depends_on: nil)
        key = key.to_sym
        dependency_keys = Array(depends_on).map(&:to_sym)
        dependency_keys.each { |dep_key| fetch(dep_key) }

        if @tickets.key?(key)
          ticket = @tickets.fetch(key)
          ticket.add_origin(origin)
          link_dependencies(ticket, dependency_keys)
          return ticket
        end

        ticket = ResourceTicket.new(
          key: key,
          revoker: revoker || -> {},
          origin: origin
        )
        @tickets[key] = ticket
        @order << key
        link_dependencies(ticket, dependency_keys)
        ticket
      end

      def fetch(key)
        @tickets.fetch(key.to_sym) do
          fail ArgumentError, "Unknown resource ticket: #{key.inspect}"
        end
      end
      alias_method :[], :fetch

      def tickets
        @order.map { |key| @tickets.fetch(key) }
      end

      def held_tickets
        tickets.find_all(&:held?)
      end

      # Release every still-held ticket, respecting dependencies. Tickets with
      # no held dependent are released first; a ticket is never released while
      # a held dependent needs it. Independent tickets keep being attempted
      # even when another release fails.
      #
      # Returns one result hash per ticket that was held when the pass started,
      # ordered leaves-first (reverse acquisition order).
      def release_pending!
        pending = held_tickets.reverse
        results = pending.map do |ticket|
          {
            key: ticket.key,
            status: :held,
            reason: :blocked_by_dependency,
            blocked_by: [],
            error: nil,
            attempts: 0
          }
        end
        by_key = results.each_with_object({}) { |result, memo| memo[result.fetch(:key)] = result }
        attempted_this_pass = {}

        loop do
          progress = false
          pending.find_all(&:held?).each do |ticket|
            result = by_key.fetch(ticket.key)
            blockers = ticket.dependents.find_all(&:held?).map(&:key)
            if blockers.any?
              result[:status] = :held
              result[:reason] = :blocked_by_dependency
              result[:blocked_by] = blockers
              next
            end

            # A revoker that already failed this pass is not invoked again;
            # it stays held and can be retried by a later pass.
            next if attempted_this_pass.key?(ticket.key)
            attempted_this_pass[ticket.key] = true

            status = ticket.attempt_release!
            result[:attempts] = ticket.release_attempts
            result[:blocked_by] = []
            if status == :revoked
              result[:status] = :revoked
              result[:reason] = :released
              progress = true
            else
              result[:status] = :held
              result[:reason] = :revoker_failed
              result[:error] = ticket.last_error
            end
          end
          break unless progress
        end

        results
      end

      private

      def link_dependencies(ticket, dependency_keys)
        dependency_keys.each do |dep_key|
          parent = fetch(dep_key)
          next if ticket.dependencies.include?(parent)
          ticket.dependencies << parent
          parent.dependents << ticket unless parent.dependents.include?(ticket)
        end
      end
    end
  end
end
