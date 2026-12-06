# frozen_string_literal: true

# Released under the MIT License.

module Multipart
  module Post
    # Helpers used by the tests: a source that can only be read once, with an
    # exact short-read schedule.
    class ChunkSource
      attr_reader :reads

      def initialize(chunks, filename: "attachment.bin", content_type: "application/octet-stream")
        @chunks = chunks.map {|chunk| chunk.to_s.b }
        @filename = filename
        @content_type = content_type
        @index = 0
        @reads = 0
      end

      def read(_length = nil, _outbuf = nil)
        @reads += 1
        chunk = @chunks[@index]
        @index += 1 if chunk
        chunk
      end

      def original_filename
        @filename
      end

      def content_type
        @content_type
      end

      def consumed?
        @index >= @chunks.size
      end
    end

    # A receiving stand-in that speaks the UploadSession transport contract
    # in memory.  It follows the same commit rules as LoopbackReceiver:
    # a duplicate whole-volume receipt is idempotent, and a missing final
    # receipt leaves the volume uncommitted.  +commit_without_receipt+ models
    # a body that was fully stored while the final receipt was lost.
    class MemoryReceiver
      attr_reader :requests, :committed, :batch

      def initialize(batch: "B", drop_after_body: [], commit_without_receipt: [])
        @batch = batch
        @drop_after_body = Array(drop_after_body)
        @commit_without_receipt = Array(commit_without_receipt)
        @requests = []
        @committed = {}
      end

      def post(volume, batch)
        index = volume.number
        body = volume.body.b

        @requests << volume

        if @drop_after_body.include?(index)
          raise IOError, "connection dropped before the final receipt"
        end

        key = [batch.to_s, index]
        if !@committed.key?(key)
          @committed[key] = body
        elsif @committed[key] != body
          return { 'x-batch-id' => batch.to_s, 'x-volume-number' => (index + 1).to_s, 'x-status' => 409 }
        end

        if @commit_without_receipt.include?(index)
          raise IOError, "connection dropped after the body was stored"
        end

        {
          'x-batch-id' => batch.to_s,
          'x-volume-number' => (index + 1).to_s
        }
      end

      def bodies
        @requests.map(&:body).map(&:b)
      end
    end
  end
end
