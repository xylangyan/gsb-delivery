# frozen_string_literal: true

require 'time'

module RSolr
  module Intake
    # The acceptance receipt issued by the receiving machine for one ticket.
    class Receipt
      attr_accessor :receipt_id, :ticket_id, :version_id, :batch_id, :status,
                    :issued_at, :fingerprint, :method, :path,
                    :address_query, :body_string, :address_bytes, :body_bytes,
                    :violations, :reconstruction, :round_trip_ok,
                    :profile, :configuration, :replayed, :related_receipt_id,
                    :send_index

      def initialize(attributes = {})
        attributes.each { |key, value| public_send(:"#{key}=", value) if respond_to?(:"#{key}=") }
        @issued_at ||= Time.now.utc
        @replayed ||= false
      end

      def accepted?
        status == 'accepted'
      end

      def rejected?
        status == 'rejected'
      end

      def replayed?
        @replayed == true
      end

      def replay_copy
        copy = dup
        copy.replayed = true
        copy
      end

      def to_h
        {
          'receipt_id' => receipt_id,
          'ticket_id' => ticket_id,
          'version_id' => version_id,
          'batch_id' => batch_id,
          'status' => status,
          'issued_at' => @issued_at.is_a?(Time) ? @issued_at.iso8601 : @issued_at,
          'fingerprint' => fingerprint,
          'replayed' => replayed?,
          'related_receipt_id' => related_receipt_id,
          'request' => {
            'method' => method,
            'path' => path,
            'address_query' => address_query,
            'body' => body_string,
            'address_bytes' => address_bytes,
            'body_bytes' => body_bytes
          },
          'violations' => (violations || []).map { |violation| violation.transform_keys(&:to_s) },
          'round_trip_ok' => round_trip_ok,
          'reconstruction' => Codec.deep_stringify(reconstruction),
          'profile' => Codec.deep_stringify(profile),
          'configuration' => Codec.deep_stringify(configuration)
        }
      end
    end

    # The receiving machine ("接件机").  It reads the actual address query and
    # body bytes of a transmission, enforces the profile byte quotas together
    # with the signed per-key address caps, decodes the bytes back into ordered
    # pairs and proves the original values/multiplicity/order are restored.
    class Receiver
      DEFAULT_PATH = 'classify'

      def initialize(profile, assignment, version_id:, batch_id: nil, path: DEFAULT_PATH)
        @profile = profile
        @assignment = assignment
        @caps = assignment.to_h { |key, tier| [key, tier.cap] }
        @version_id = version_id
        @batch_id = batch_id
        @path = path
      end

      def receive(ticket, route, fingerprint: nil, receipt_id: nil, related_receipt_id: nil)
        decoded_address = Codec.decode(route.address_query)
        decoded_body = Codec.decode(route.body_string)
        reconstructed_pairs = decoded_address + decoded_body
        round_trip_ok = reconstructed_pairs == ticket.pairs

        violations = route.violations(@caps, @profile)
        status = violations.empty? && round_trip_ok ? 'accepted' : 'rejected'

        Receipt.new(
          receipt_id: receipt_id || deterministic_receipt_id(ticket, fingerprint),
          ticket_id: ticket.id,
          version_id: @version_id,
          batch_id: @batch_id,
          status: status,
          fingerprint: fingerprint,
          method: 'POST',
          path: @path,
          address_query: route.address_query,
          body_string: route.body_string,
          address_bytes: route.address_bytes,
          body_bytes: route.body_bytes,
          violations: violations,
          round_trip_ok: round_trip_ok,
          related_receipt_id: related_receipt_id,
          reconstruction: {
            address_pairs: decoded_address,
            body_pairs: decoded_body,
            merged_pairs: reconstructed_pairs,
            key_counts: Codec.key_counts(reconstructed_pairs)
          },
          profile: @profile.to_h,
          configuration: @assignment.to_h { |key, tier| [key, tier.to_h] }
        )
      end

      def deterministic_receipt_id(ticket, fingerprint)
        digest = fingerprint ? fingerprint[0, 10] : Codec.fingerprint(@version_id, ticket.id, ticket.pairs.to_s)[0, 10]
        "RCPT-#{@version_id}-#{ticket.id}-#{digest}"
      end
    end

    # Transport that delivers a route straight to the in-process receiving
    # machine.  It stands in for the real HTTP hop while still handing the
    # receiver the exact wire strings the client would have emitted.
    class InProcessTransport
      def initialize(receiver)
        @receiver = receiver
      end

      def transmit(ticket, route, fingerprint: nil, receipt_id: nil, related_receipt_id: nil)
        @receiver.receive(
          ticket, route,
          fingerprint: fingerprint,
          receipt_id: receipt_id,
          related_receipt_id: related_receipt_id
        )
      end
    end
  end
end
