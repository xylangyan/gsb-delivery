# frozen_string_literal: true

require "digest"
require "set"

module ZipKit
  module Resumable
    # The durable outcome of one append request, as known to the storage.
    # Returned by {AppendStorage#query_request} and by successful appends.
    class AppendRequest
      STATUSES = %w[pending landed failed].freeze

      attr_reader :request_id, :purpose, :job_id, :run_id, :item_key,
                  :expected_end, :offset, :end_offset, :bytesize, :sha256,
                  :status

      def initialize(request_id:, purpose:, expected_end:, offset:, end_offset:,
                     bytesize:, sha256:, status:, job_id: nil, run_id: nil, item_key: nil)
        @request_id = request_id
        @purpose = purpose
        @job_id = job_id
        @run_id = run_id
        @item_key = item_key
        @expected_end = expected_end
        @offset = offset
        @end_offset = end_offset
        @bytesize = bytesize
        @sha256 = sha256
        @status = status
      end

      def landed?
        @status == "landed"
      end

      def failed?
        @status == "failed"
      end

      def to_h
        {
          "request_id" => request_id,
          "purpose" => purpose,
          "job_id" => job_id,
          "run_id" => run_id,
          "item_key" => item_key,
          "expected_end" => expected_end,
          "offset" => offset,
          "end_offset" => end_offset,
          "bytesize" => bytesize,
          "sha256" => sha256,
          "status" => status
        }
      end
    end

    # The receipt returned to the writer after a conditional append lands.
    AppendReceipt = Struct.new(:request_id, :offset, :end_offset, :bytesize, :sha256, keyword_init: true)

    # Fault-injection helpers shared by the storage doubles. A matcher is a
    # `Regexp` (or any object responding to `#===`) matched against the append
    # request id. When a matching append lands, the storage records it as landed
    # and then raises {ReceiptLost}, simulating a success response that is
    # dropped on the way back to the job worker.
    module ReceiptFaults
      def initialize_receipt_faults
        @dropped_receipt_ids = Set.new
        @dropped_receipt_matchers = []
        @failed_request_ids = Set.new
      end

      # Drop the success receipt (after the bytes land) for one exact request id.
      def lose_receipt!(request_id)
        @dropped_receipt_ids << request_id
      end

      # Drop the success receipt for every new request whose id matches.
      def lose_receipts_matching!(matcher)
        @dropped_receipt_matchers << matcher
      end

      # Mark a request as failed at the storage side. Used to simulate a
      # terminal storage failure that the job can discover by querying.
      def fail_request!(request_id)
        @failed_request_ids << request_id
        if (req = @requests[request_id])
          req.instance_variable_set(:@status, "failed")
        end
      end

      private

      def receipt_is_dropped?(request_id)
        return true if @dropped_receipt_ids.include?(request_id)
        @dropped_receipt_matchers.any? { |matcher| matcher === request_id }
      end

      def maybe_drop_receipt!(request)
        raise ReceiptLost.new(
          request_id: request.request_id,
          landed_offset: request.offset,
          bytesize: request.bytesize
        ) if receipt_is_dropped?(request.request_id)
      end
    end

    # A contiguous, append-only object store used as the primary storage double
    # in the sample and in most acceptance tests.
    #
    # The object keeps one binary buffer; every write is a *conditional append
    # at a specified end*: the caller must pass the end offset it expects
    # (`expected_end`), and the append only proceeds when that equals the
    # current object size. Each append carries a client-generated request id,
    # making retries idempotent and making every held request queryable after a
    # job restart via {#query_request}.
    #
    # The store never rewrites or truncates existing bytes: a half-written entry
    # left by a dead job stays in the object forever and is simply not referenced
    # by the final central directory.
    class MemoryObjectStorage
      include ReceiptFaults

      attr_reader :object_key, :requests

      def initialize(object_key: "exports/partner-bundle.zip", initial_bytes: +"")
        @object_key = object_key
        @bytes = initial_bytes.b
        @requests = {}
        @mutex = Mutex.new
        initialize_receipt_faults
      end

      # Current end offset (== byte size) of the archive object.
      def size
        @bytes.bytesize
      end
      alias_method :object_size, :size

      # The complete contiguous object bytes. Only valid for the contiguous
      # storage; the offset-simulating double is sparse and must be read by
      # ranges or materialized to a file.
      def archive_bytes
        @bytes.dup
      end

      def object_digest
        Digest::SHA256.hexdigest(@bytes)
      end

      # Conditionally append `bytes` at `expected_end`.
      #
      # @param request_id[String] idempotency key / held-request identifier
      # @param expected_end[Integer] the end offset the caller believes the object has
      # @param bytes[String] binary bytes to append
      # @param purpose[String] semantic purpose (`local_header`, `payload`, ...)
      # @return [AppendReceipt] the actual landing offset and new end
      # @raise [StorageConflict] when `expected_end` does not match the current end
      # @raise [ReceiptLost] when the append landed but the receipt is faulted away
      def append(request_id:, expected_end:, bytes:, purpose: "append",
                 job_id: nil, run_id: nil, item_key: nil)
        payload = bytes.b
        @mutex.synchronize do
          if (existing = @requests[request_id])
            return receipt_for(existing) if existing.landed?
            raise Error, "Append request #{request_id} already exists with status #{existing.status}"
          end

          actual_end = @bytes.bytesize
          unless expected_end == actual_end
            raise StorageConflict.new(
              "Conditional append for #{@object_key} expected end #{expected_end} " \
              "but the object ends at #{actual_end}",
              expected_end: expected_end,
              actual_end: actual_end,
              object_key: @object_key
            )
          end

          offset = actual_end
          @bytes << payload
          end_offset = @bytes.bytesize
          sha = Digest::SHA256.hexdigest(payload)
          status = @failed_request_ids.include?(request_id) ? "failed" : "landed"
          request = AppendRequest.new(
            request_id: request_id,
            purpose: purpose,
            job_id: job_id,
            run_id: run_id,
            item_key: item_key,
            expected_end: expected_end,
            offset: offset,
            end_offset: end_offset,
            bytesize: payload.bytesize,
            sha256: sha,
            status: status
          )
          @requests[request_id] = request
          maybe_drop_receipt!(request) if request.landed?
          receipt_for(request)
        end
      end

      # Look up a held append request and its outcome. Returns `nil` when the
      # request id is unknown to the storage (the request never reached it).
      def query_request(request_id)
        @requests[request_id]
      end

      # Read exactly `length` bytes starting at `offset`. Returns `nil` when the
      # range is not fully present in the object.
      def read_at(offset, length)
        return +"" if length.zero?
        slice = @bytes.byteslice(offset, length)
        return nil if slice.nil? || slice.bytesize != length
        slice.b
      end

      private

      def receipt_for(request)
        AppendReceipt.new(
          request_id: request.request_id,
          offset: request.offset,
          end_offset: request.end_offset,
          bytesize: request.bytesize,
          sha256: request.sha256
        )
      end
    end
  end
end
