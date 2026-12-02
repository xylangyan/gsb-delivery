# frozen_string_literal: true

require "digest"
require "fileutils"

module ZipKit
  module Resumable
    # A storage double that simulates a real offset space instead of a compact
    # byte buffer.
    #
    # Appended segments are kept in a sparse logical address space keyed by the
    # *actual landing offset* reported by the (possibly simulated) backend. A
    # pluggable offset policy may move a new append to a far-away extent - for
    # example placing the third entry's local header at `0x1_0000_0000 + ...`,
    # beyond the 32-bit ZIP offset limit - while only the few real bytes of the
    # sample are stored. Ranges are read back at their absolute offsets, and
    # the address space can be materialized into a sparse file so a standard ZIP
    # reader (rubyzip, Archive Utility, ...) can open the result through the
    # central directory and exercise the ZIP64 offset path.
    #
    # Conditional append semantics are preserved: the caller passes the end it
    # expects (the `end_offset` from the previous receipt), and the store
    # verifies it against its current end before invoking the offset policy.
    class SparseOffsetStorage
      include ReceiptFaults

      # The offset policy is called with the provisional request metadata, the
      # expected end and the payload; it must return the absolute landing offset
      # (>= expected_end). Returning `nil` places the append at `expected_end`.
      OffsetPolicy = ->(_request, expected_end, _bytes) { expected_end }

      attr_reader :object_key, :requests, :segments, :offset_policy

      def initialize(object_key: "exports/partner-bundle.zip", offset_policy: nil)
        @object_key = object_key
        @segments = [] # Ordered list of [landing_offset, binary_bytes]
        @end_offset = 0
        @requests = {}
        @offset_policy = offset_policy || OffsetPolicy
        @mutex = Mutex.new
        initialize_receipt_faults
      end

      # The highest occupied end of the simulated address space.
      def size
        @end_offset
      end
      alias_method :object_size, :size

      def append(request_id:, expected_end:, bytes:, purpose: "append",
                 job_id: nil, run_id: nil, item_key: nil)
        payload = bytes.b
        @mutex.synchronize do
          if (existing = @requests[request_id])
            return receipt_for(existing) if existing.landed?
            raise Error, "Append request #{request_id} already exists with status #{existing.status}"
          end

          unless expected_end == @end_offset
            raise StorageConflict.new(
              "Conditional append for #{@object_key} expected end #{expected_end} " \
              "but the simulated object ends at #{@end_offset}",
              expected_end: expected_end,
              actual_end: @end_offset,
              object_key: @object_key
            )
          end

          provisional = AppendRequest.new(
            request_id: request_id,
            purpose: purpose,
            job_id: job_id,
            run_id: run_id,
            item_key: item_key,
            expected_end: expected_end,
            offset: expected_end,
            end_offset: expected_end + payload.bytesize,
            bytesize: payload.bytesize,
            sha256: Digest::SHA256.hexdigest(payload),
            status: "pending"
          )

          landing = @offset_policy.call(provisional, expected_end, payload)
          landing = expected_end if landing.nil?
          landing = landing.to_i
          raise StorageConflict, "Offset policy returned landing #{landing} before expected end #{expected_end}" if landing < expected_end

          @segments << [landing, payload]
          new_end = landing + payload.bytesize
          @end_offset = new_end if new_end > @end_offset

          status = @failed_request_ids.include?(request_id) ? "failed" : "landed"
          request = AppendRequest.new(
            request_id: request_id,
            purpose: purpose,
            job_id: job_id,
            run_id: run_id,
            item_key: item_key,
            expected_end: expected_end,
            offset: landing,
            end_offset: new_end,
            bytesize: payload.bytesize,
            sha256: provisional.sha256,
            status: status
          )
          @requests[request_id] = request
          maybe_drop_receipt!(request) if request.landed?
          receipt_for(request)
        end
      end

      def query_request(request_id)
        @requests[request_id]
      end

      # Read `length` bytes at absolute `offset`, stitching together the stored
      # segments. Unallocated holes in the simulated address space read as zero
      # bytes, exactly like holes in a sparse file.
      def read_at(offset, length)
        return +"" if length.zero?
        result = String.new(encoding: Encoding::BINARY)
        position = offset
        remaining = length
        while remaining.positive?
          segment = @segments.find { |segment_offset, segment_bytes| segment_offset <= position && position < segment_offset + segment_bytes.bytesize }
          if segment
            segment_offset, segment_bytes = segment
            skip = position - segment_offset
            take = [remaining, segment_bytes.bytesize - skip].min
            result << segment_bytes.byteslice(skip, take)
            position += take
            remaining -= take
          else
            next_segment_offset = @segments.map(&:first).find { |segment_offset| segment_offset > position }
            zero_take = next_segment_offset ? [remaining, next_segment_offset - position].min : remaining
            result << ("\0".b * zero_take)
            position += zero_take
            remaining -= zero_take
          end
        end
        result
      end

      # Write every segment at its simulated offset into `path`, producing a
      # sparse file whose apparent size matches the simulated address space.
      def materialize_to(path)
        FileUtils.mkdir_p(File.dirname(path))
        File.open(path, "w+b") do |file|
          @segments.sort_by { |segment_offset, _| segment_offset }.each do |segment_offset, segment_bytes|
            file.seek(segment_offset)
            file.write(segment_bytes)
          end
          file.flush
        end
        path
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
