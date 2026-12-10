class Rollup
  module Ledger
    class DayAccount
      attr_reader :ledger, :date, :opened_at

      def initialize(ledger, date)
        @ledger = ledger
        @date = Support.coerce_date(date)
        @opened_at = Time.now.utc
      end

      def zone
        @ledger.zone
      end

      # Original signed receipts that evidence this day, loaded from immutable storage.
      def original_receipts
        @ledger.store.all_receipts(zone).select { |r| r.intersects_day?(@date) }
      end
      alias receipts original_receipts

      def original_tickets
        @ledger.store.tickets_for_date(zone, @date)
      end
      alias tickets original_tickets

      def verify_originals!(secret = nil)
        original_receipts.each { |receipt| receipt.verify!(secret) if receipt.signature }
        true
      end

      def report
        @ledger.report(@date)
      end
      alias reconcile report

      def add_receipt(receipt)
        @ledger.submit_receipt(receipt)
      end
      alias ingest add_receipt

      def add_ticket(ticket)
        @ledger.submit_ticket(ticket)
      end

      # A correction is scoped by the coverages it actually proves; it may publish
      # every day segment the correction covers atomically.
      def apply_correction(correction)
        @ledger.correct(correction)
      end
      alias correct apply_correction

      def revoke(ticket_ids, **options)
        @ledger.revoke(ticket_ids, **options)
      end

      def revoke_slice(receipt_id, **options)
        @ledger.revoke_receipt(receipt_id, **options)
      end

      def publish!
        @ledger.recalculate(@date)
      end

      def latest_publication
        @ledger.latest_publication(zone, @date)
      end

      def to_h
        {
          zone: zone, date: @date.iso8601, opened_at: @opened_at.utc.iso8601,
          original_receipt_ids: original_receipts.map(&:id),
          original_ticket_ids: original_tickets.map(&:id),
          report: report.to_h
        }
      end
    end
  end
end
