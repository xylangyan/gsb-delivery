# frozen_string_literal: true

require "digest"
require "json"
require "time"

module ZipKit
  module Resumable
    # One partner original listed on the source manifest (来源单).
    #
    # The manifest carries exactly the two credentials used for reconciliation:
    # the partner object `version` and the whole-item `digest` (SHA-256 of the
    # unmodified original bytes). The archive entry is stored (no compression)
    # so the digest can be checked directly against the payload bytes found in
    # the archive object.
    class SourceItem
      attr_reader :key, :archive_name, :version, :digest, :size, :mtime_epoch, :content

      def initialize(key:, archive_name:, version:, content:, digest: nil, mtime: Time.utc(2026, 12, 3, 8, 0, 0))
        @key = key.to_s
        @archive_name = archive_name.to_s
        @version = version.to_s
        @content = content.b
        @size = @content.bytesize
        @digest = digest || Digest::SHA256.hexdigest(@content)
        @mtime_epoch = mtime.to_i
      end

      def mtime
        Time.at(@mtime_epoch).utc
      end

      # Yield the original bytes in fixed-size chunks.
      def each_chunk(chunk_size)
        return enum_for(:each_chunk, chunk_size) unless block_given?
        offset = 0
        while offset < @size
          yield @content.byteslice(offset, chunk_size)
          offset += chunk_size
        end
      end

      def to_h
        {
          "key" => @key,
          "archive_name" => @archive_name,
          "version" => @version,
          "digest_algorithm" => "sha256",
          "digest" => @digest,
          "size" => @size,
          "mtime_epoch" => @mtime_epoch
        }
      end
    end

    # The source manifest (来源单): the ordered list of partner originals that
    # must become entries in the downloadable ZIP.
    class SourceManifest
      attr_reader :manifest_id, :issued_at, :items

      def initialize(items, manifest_id: "GSB1109-PERSONAL-43925/source-manifest", issued_at: "2026-12-03T00:00:00Z")
        @manifest_id = manifest_id
        @issued_at = issued_at
        @items = items.to_a
        @by_key = @items.each_with_object({}) { |item, hash| hash[item.key] = item }
      end

      def [](key)
        @by_key[key.to_s]
      end

      def each(&block)
        @items.each(&block)
      end

      def map(&block)
        @items.map(&block)
      end

      def size
        @items.size
      end

      # Metadata-only representation safe to persist as the 来源单 JSON artifact.
      def to_h
        {
          "manifest_id" => @manifest_id,
          "issued_at" => @issued_at,
          "digest_algorithm" => "sha256",
          "items" => @items.map(&:to_h)
        }
      end

      def write_json(path)
        File.write(path, JSON.pretty_generate(to_h), encoding: "UTF-8")
        path
      end
    end

    # Serves partner originals to the export job. The fault plan simulates the
    # real-world fetch failures from the scenario: a key can be configured to
    # deliver only the first N chunks on its *first* fetch and then interrupt,
    # leaving the exporter with a local header and a payload prefix that is not
    # a complete item. Later fetches (new job) succeed and return the whole
    # original.
    class PartnerSourceStore
      attr_reader :chunk_size, :fetch_counts

      def initialize(manifest, fault_plan: {}, chunk_size: 24)
        @manifest = manifest
        @fault_plan = fault_plan.transform_keys(&:to_s)
        @chunk_size = chunk_size
        @fetch_counts = Hash.new(0)
      end

      # Returns a chunk enumerator for `item`. Each call counts as one fetch.
      def open(item)
        key = item.key
        @fetch_counts[key] += 1
        fetch_number = @fetch_counts[key]
        fault = @fault_plan[key]

        Enumerator.new do |yielder|
          emitted_chunks = 0
          item.each_chunk(@chunk_size) do |chunk|
            yielder << chunk
            emitted_chunks += 1
            if fault && fetch_number == 1 && fault[:interrupt_after_chunks] &&
               emitted_chunks >= fault[:interrupt_after_chunks]
              raise SourceInterrupted,
                    "Partner source #{key} (#{item.version}) interrupted after " \
                    "#{emitted_chunks} chunk(s); only #{emitted_chunks * @chunk_size} " \
                    "bytes of #{item.size} were delivered"
            end
          end
        end
      end

      def fetch_attempts(key)
        @fetch_counts[key.to_s]
      end
    end
  end
end
