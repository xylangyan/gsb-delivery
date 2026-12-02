# frozen_string_literal: true

module ZipKit
  module Resumable
    # Base class for all errors raised by the resumable export machinery.
    class Error < StandardError; end

    # Raised when a conditional append is offered with an `expected_end` that
    # does not match the current end of the archive object. This is the storage
    # level fencing that makes "append at a specified end" safe across jobs.
    class StorageConflict < Error
      attr_reader :expected_end, :actual_end, :object_key

      def initialize(message = nil, expected_end: nil, actual_end: nil, object_key: nil)
        super(message)
        @expected_end = expected_end
        @actual_end = actual_end
        @object_key = object_key
      end
    end

    # Raised by a storage double (or a real gateway abstraction) when an append
    # has landed durably but its success response is lost before the job ledger
    # records the confirmation. The request remains queryable via
    # {AppendStorage#query_request}.
    class ReceiptLost < Error
      attr_reader :request_id, :landed_offset, :bytesize

      def initialize(request_id:, landed_offset:, bytesize:)
        @request_id = request_id
        @landed_offset = landed_offset
        @bytesize = bytesize
        super(
          "Append request #{request_id} landed at offset #{landed_offset} " \
          "(#{bytesize} bytes), but its success receipt was lost before the " \
          "job ledger was updated; reopen the job and query the request"
        )
      end
    end

    # Raised (or returned as an assessment) when the bytes already present in the
    # archive cannot be proven to be a complete, authentic entry using the
    # credentials held by the job. The missing evidence is listed explicitly;
    # a byte range that merely has the expected length is never accepted.
    class EvidenceInsufficient < Error
      attr_reader :item_key, :missing_evidence, :assessment

      def initialize(item_key:, missing_evidence:, assessment: nil)
        @item_key = item_key
        @missing_evidence = missing_evidence
        @assessment = assessment
        super(
          "Cannot adopt the existing bytes for #{item_key}; missing evidence: " \
          "#{missing_evidence.join("; ")}"
        )
      end
    end

    # Raised by callback fencing when a status callback arrives from a previous
    # job run (or for a different archive path). Such callbacks must not mutate
    # the state of the current job.
    class StaleCallback < Error
      attr_reader :run_id, :archive_path, :current_run_id

      def initialize(run_id:, archive_path:, current_run_id:)
        @run_id = run_id
        @archive_path = archive_path
        @current_run_id = current_run_id
        super(
          "Callback from run #{run_id} for #{archive_path} is stale; the active " \
          "run is #{current_run_id}"
        )
      end
    end

    # Raised when a recipient tries to download an archive whose central
    # directory has not been committed yet. Before finalization recipients only
    # observe the "preparing" state.
    class NotReady < Error; end

    # Raised by a partner source reader when fetching an original fails or is
    # interrupted before the whole object has been delivered.
    class SourceFetchError < Error; end

    # A source fetch that delivered some prefix chunks and then broke off. The
    # bytes already appended to the archive stay in place (append-only) and are
    # later skipped by the central directory.
    class SourceInterrupted < SourceFetchError; end
  end
end
