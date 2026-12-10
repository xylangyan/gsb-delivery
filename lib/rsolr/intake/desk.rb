# frozen_string_literal: true

require 'digest'

module RSolr
  module Intake
    # Facade over the planner, the versioned ledger and the receiving
    # transport.  Submitting a ticket computes a content fingerprint; within
    # one intake version an identical query is served from the ledger and the
    # transport is never invoked again.
    class Desk
      attr_reader :spec, :ledger, :send_count, :replay_count

      def initialize(spec)
        @spec = spec
        @ledger = Ledger.new
        @send_count = 0
        @replay_count = 0
      end

      def register_version(version_id, profile, assignment)
        @ledger.register_version(version_id, profile, assignment)
      end

      def fingerprint_for(ticket, version_id)
        Codec.fingerprint(version_id.to_s, ticket.id, Codec.canonical(ticket.pairs))
      end

      # Send one ticket route unless the same query was already confirmed (or
      # terminal) under this version; returns the authoritative Receipt.
      def submit(ticket, version_id, route)
        version = @ledger.version(version_id)
        fingerprint = fingerprint_for(ticket, version_id)
        existing = @ledger.find_by_fingerprint(version.id, fingerprint)
        if existing
          @replay_count += 1
          return existing.replay_copy
        end

        @send_count += 1
        receiver = Receiver.new(
          version.profile, version.assignment,
          version_id: version.id, batch_id: @spec.batch_id
        )
        receipt = InProcessTransport.new(receiver).transmit(
          ticket, route, fingerprint: fingerprint
        )
        @ledger.store(receipt)
        receipt
      end

      # Re-fetch an already submitted query.  Always returns the original
      # acceptance result for the version without re-sending.
      def fetch(ticket_id, version_id)
        ticket = @spec.ticket(ticket_id)
        fingerprint = fingerprint_for(ticket, version_id)
        receipt = @ledger.find_by_fingerprint(version_id.to_s, fingerprint)
        raise ArgumentError, "no accepted request for #{ticket_id} under version #{version_id}" unless receipt

        @replay_count += 1
        receipt.replay_copy
      end

      def repeat_fetch(ticket_id, version_id, times)
        ::Array.new(times) { fetch(ticket_id, version_id) }
      end

      def reconcile(ticket_id)
        @ledger.reconcile(ticket_id)
      end
    end
  end
end
