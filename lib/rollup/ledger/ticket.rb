class Rollup
  module Ledger
    class Ticket
      attr_reader :id, :zone, :amount, :occurred_at, :metadata
      attr_accessor :revoked, :revocation_id

      def initialize(id:, amount: 0, occurred_at: nil, date: nil, zone: "inventory",
                    revoked: false, revocation_id: nil, metadata: {})
        @id = id.to_s
        @zone = zone.to_s
        @amount = Support.normalize_amount(amount) || 0
        @occurred_at = Support.coerce_time(occurred_at, date) if occurred_at || date
        @occurred_at ||= Time.utc(Support.coerce_date(date || Time.now.utc).year,
                                  Support.coerce_date(date || Time.now.utc).month,
                                  Support.coerce_date(date || Time.now.utc).day)
        @revoked = revoked
        @revocation_id = revocation_id
        @metadata = metadata || {}
      end

      def date
        @occurred_at.utc.to_date
      end

      def active?
        !@revoked
      end

      def revoke!(revocation_id)
        @revoked = true
        @revocation_id = revocation_id.to_s
      end

      def to_h
        {
          id: @id, zone: @zone, amount: @amount,
          occurred_at: @occurred_at.utc.iso8601, date: date.iso8601,
          revoked: @revoked, revocation_id: @revocation_id, metadata: @metadata
        }
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end

      def self.from_hash(h)
        h = h.transform_keys(&:to_sym)
        new(
          id: h[:id] || h[:ticket_id],
          amount: h[:amount],
          occurred_at: h[:occurred_at] || h[:at] || h[:time],
          date: h[:date] || h[:day],
          zone: h[:zone] || "inventory",
          revoked: h[:revoked] || h[:cancelled] || false,
          revocation_id: h[:revocation_id],
          metadata: h[:metadata] || {}
        )
      end
    end

    class Revocation
      attr_reader :id, :zone, :ticket_ids, :receipt_ids, :reason, :issued_at, :signature

      def initialize(id:, ticket_ids: [], receipt_ids: [], reason: "revoked", zone: "inventory",
                     issued_at: nil, signature: nil)
        @id = id.to_s
        @zone = zone.to_s
        @ticket_ids = Array(ticket_ids).map(&:to_s)
        @receipt_ids = Array(receipt_ids).map(&:to_s)
        @reason = reason.to_s
        @issued_at = Support.coerce_time(issued_at) if issued_at
        @issued_at ||= Time.now.utc
        @signature = signature
      end

      def to_h
        {
          id: @id, zone: @zone, ticket_ids: @ticket_ids, receipt_ids: @receipt_ids,
          reason: @reason, issued_at: @issued_at.utc.iso8601, signature: @signature
        }
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end

      def self.from_hash(h)
        h = h.transform_keys(&:to_sym)
        new(
          id: h[:id] || h[:revocation_id],
          ticket_ids: h[:ticket_ids] || h[:tickets] || [],
          receipt_ids: h[:receipt_ids] || h[:receipts] || [],
          reason: h[:reason] || "revoked",
          zone: h[:zone] || "inventory",
          issued_at: h[:issued_at] || h[:created_at],
          signature: h[:signature]
        )
      end
    end
  end
end
