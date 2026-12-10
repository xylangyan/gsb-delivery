# frozen_string_literal: true

module RSolr
  module Intake
    # Versioned acceptance ledger.
    #
    # Each intake version owns its quota profile and signed tier configuration
    # and its own fingerprint index.  A repeated identical query under the same
    # version resolves to the already-confirmed receipt and never touches the
    # transport again.  Receipts are retained across version changes so sent
    # requests stay reconcilable and quota-affected tickets can be queried
    # for their newest acceptance status.
    class Ledger
      class Version
        attr_reader :id, :profile, :assignment, :created_at

        def initialize(id, profile, assignment)
          @id = id.to_s
          @profile = profile
          @assignment = assignment
          @created_at = Time.now.utc
        end

        def to_h
          {
            id: id,
            created_at: @created_at.iso8601,
            profile: profile.to_h,
            configuration: assignment.to_h { |key, tier| [key, tier.to_h] }
          }
        end
      end

      def initialize
        @versions = {}
        @receipts = []
        @receipt_by_id = {}
        @fingerprint_index = {}
      end

      def register_version(id, profile, assignment)
        version = Version.new(id, profile, assignment)
        @versions[version.id] = version
        version
      end

      def version(id)
        @versions.fetch(id.to_s)
      end

      def version_ids
        @versions.keys
      end

      def store(receipt)
        @receipts << receipt
        @receipt_by_id[receipt.receipt_id] = receipt
        @fingerprint_index[[receipt.version_id, receipt.fingerprint]] = receipt if receipt.fingerprint
        receipt
      end

      def find_by_fingerprint(version_id, fingerprint)
        @fingerprint_index[[version_id.to_s, fingerprint]]
      end

      def receipt(id)
        @receipt_by_id[id.to_s]
      end

      def receipts_for_version(version_id)
        @receipts.select { |receipt| receipt.version_id == version_id.to_s }
      end

      # Every acceptance record for one original ticket across all versions,
      # oldest first - the cross-version reconciliation view.
      def reconcile(ticket_id)
        @receipts.select { |receipt| receipt.ticket_id == ticket_id.to_s }
                 .sort_by { |receipt| [receipt.issued_at, receipt.receipt_id] }
      end

      def all_receipts
        @receipts.dup
      end

      def stats
        by_version = @versions.keys.to_h do |version_id|
          receipts = receipts_for_version(version_id)
          [
            version_id,
            {
              total: receipts.size,
              accepted: receipts.count(&:accepted?),
              rejected: receipts.count(&:rejected?),
              receipt_ids: receipts.map(&:receipt_id)
            }
          ]
        end
        {
          versions: @versions.values.map(&:to_h),
          unique_receipts: @receipts.size,
          by_version: by_version
        }
      end
    end
  end
end
