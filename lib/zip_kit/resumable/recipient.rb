# frozen_string_literal: true

module ZipKit
  module Resumable
    # The recipient-facing view of an export job. Until the central directory
    # and EOCD have been committed (ledger status `completed`) every consumer
    # sees only "preparing" and cannot fetch the archive. After completion the
    # gate hands out the object bytes through the storage.
    class DeliveryGate
      STATE_PREPARING = "preparing"
      STATE_READY = "ready"

      def initialize(ledger)
        @ledger = ledger
      end

      def state
        @ledger.completed? ? STATE_READY : STATE_PREPARING
      end

      def ready?
        @ledger.completed?
      end

      def snapshot
        committed = @ledger.data["items"].count { |_key, item| item["committed_entry"] }
        total = @ledger.data["items"].size
        {
          job_id: @ledger.job_id,
          archive_path: @ledger.archive_path,
          state: state,
          committed_entries: committed,
          total_entries: total,
          run_id: @ledger.run_id,
          epoch: @ledger.epoch
        }
      end

      # Returns the complete archive bytes for a contiguous storage double.
      # Raises {NotReady} while packaging is still in progress.
      def fetch_zip!(storage)
        raise NotReady, "Archive #{@ledger.archive_path} is still preparing" unless ready?
        raise Error, "Storage #{storage.class} does not provide contiguous archive bytes" unless storage.respond_to?(:archive_bytes)
        storage.archive_bytes
      end
    end
  end
end
