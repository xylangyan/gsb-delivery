# frozen_string_literal: true

require "digest"
require "zlib"

module ZipKit
  module Resumable
    # Parses the small set of ZIP record structures this layer emits and reads.
    # It is intentionally dependency-free beyond zlib so recovery can verify
    # candidate bytes straight from the storage ranges.
    class EntryProbe
      LF_SIGNATURE = 0x04034b50
      DD_SIGNATURE = 0x08074b50
      CD_SIGNATURE = 0x02014b50
      EOCD_SIGNATURE = 0x06054b50
      ZIP64_EOCD_SIGNATURE = 0x06064b50
      ZIP64_LOCATOR_SIGNATURE = 0x07064b50
      ZIP64_EXTRA_TAG = 0x0001
      FOUR_BYTE_MAX_UINT = 0xFFFFFFFF
      TWO_BYTE_MAX_UINT = 0xFFFF

      LocalHeader = Struct.new(
        :signature, :version_needed, :flags, :method, :dos_time, :dos_date,
        :crc32, :compressed_size, :uncompressed_size, :name, :extra,
        :extra_blocks, :header_size, :zip64,
        keyword_init: true
      )

      # Parse a complete local file header blob (the bytes of one
      # `local_header` append request).
      def self.parse_local_header(blob)
        raise Error, "Local header is only #{blob.bytesize} bytes" if blob.bytesize < 30
        signature, version_needed, flags, method, dos_time, dos_date,
          crc32, compressed_size, uncompressed_size, name_length, extra_length =
          blob.byteslice(0, 30).unpack("VvvvvvVVVvv")

        unless signature == LF_SIGNATURE
          raise Error, "Bad local file header signature 0x%08X" % signature
        end

        name = blob.byteslice(30, name_length)
        extra = blob.byteslice(30 + name_length, extra_length) || +"".b
        header_size = 30 + name_length + extra_length
        extra_blocks = parse_extra_blocks(extra)
        zip64_block = extra_blocks.find { |block| block[:tag] == ZIP64_EXTRA_TAG }
        zip64 = zip64_block ? parse_local_zip64_extra(zip64_block[:data]) : nil

        LocalHeader.new(
          signature: signature,
          version_needed: version_needed,
          flags: flags,
          method: method,
          dos_time: dos_time,
          dos_date: dos_date,
          crc32: crc32,
          compressed_size: compressed_size,
          uncompressed_size: uncompressed_size,
          name: name,
          extra: extra,
          extra_blocks: extra_blocks,
          header_size: header_size,
          zip64: zip64
        )
      end

      # Parse a data descriptor blob. `payload_size` selects the 8-byte size
      # encoding when the entry is ZIP64-sized.
      def self.parse_data_descriptor(blob, payload_size)
        cursor = 0
        has_signature = blob.bytesize >= 4 && blob.byteslice(0, 4).unpack1("V") == DD_SIGNATURE
        cursor += 4 if has_signature

        crc32 = blob.byteslice(cursor, 4).unpack1("V")
        cursor += 4

        if payload_size > FOUR_BYTE_MAX_UINT
          compressed_size = blob.byteslice(cursor, 8).unpack1("Q<")
          cursor += 8
          uncompressed_size = blob.byteslice(cursor, 8).unpack1("Q<")
          cursor += 8
        else
          compressed_size = blob.byteslice(cursor, 4).unpack1("V")
          cursor += 4
          uncompressed_size = blob.byteslice(cursor, 4).unpack1("V")
          cursor += 4
        end

        {
          has_signature: has_signature,
          crc32: crc32,
          compressed_size: compressed_size,
          uncompressed_size: uncompressed_size,
          total_size: cursor
        }
      end

      # Walk a ZIP extra field blob into `[{tag:, data:}]` blocks.
      def self.parse_extra_blocks(extra)
        blocks = []
        cursor = 0
        while cursor + 4 <= extra.bytesize
          tag = extra.byteslice(cursor, 2).unpack1("v")
          size = extra.byteslice(cursor + 2, 2).unpack1("v")
          data = extra.byteslice(cursor + 4, size) || +"".b
          blocks << { tag: tag, size: size, data: data }
          cursor += 4 + size
          break if size.zero?
        end
        blocks
      end

      def self.parse_local_zip64_extra(data)
        {
          uncompressed_size: data.byteslice(0, 8).unpack1("Q<"),
          compressed_size: data.byteslice(8, 8).unpack1("Q<")
        }
      end
    end

    # Result of an evidence assessment. `complete?` is true only when every
    # required credential and structural check passes.
    class RecoveryAssessment
      attr_reader :complete, :entry, :evidence, :missing_evidence, :candidate_range

      def initialize(complete:, entry: nil, evidence: [], missing_evidence: [], candidate_range: nil)
        @complete = complete
        @entry = entry
        @evidence = evidence
        @missing_evidence = missing_evidence
        @candidate_range = candidate_range
      end

      def complete?
        @complete
      end
    end

    # Decides whether bytes already appended for an uncommitted item can be
    # adopted by a reopened job.
    #
    # Acceptance requires ALL of the following, not just a plausible length:
    #
    # 1. the source manifest carries a non-empty object version and whole-item
    #    digest;
    # 2. every held append request of the latest attempt is confirmed by the
    #    storage query at a concrete offset, with content hashes matching the
    #    pre-append WAL records and contiguous landing positions;
    # 3. the local header parses, names the right archive entry and uses a data
    #    descriptor;
    # 4. the data descriptor's CRC32 and sizes agree with the payload bytes read
    #    back from the object;
    # 5. the recomputed SHA-256 of the payload equals the manifest whole-item
    #    digest.
    #
    # Any failure is collected as a human-readable missing-evidence entry.
    class EvidenceGate
      def assess(storage:, item:, attempt:)
        missing = []
        evidence = []

        if item.digest.to_s.empty?
          missing << "source_manifest.digest: 来源单缺少整件摘要 (digest sha256)"
        else
          evidence << "source_manifest.digest=sha256:#{item.digest[0, 12]}"
        end
        if item.version.to_s.empty?
          missing << "source_manifest.version: 来源单缺少对象版本"
        else
          evidence << "source_manifest.version=#{item.version}"
        end

        request_records = Array(attempt["requests"])
        if request_records.empty?
          return RecoveryAssessment.new(
            complete: false,
            missing_evidence: missing + ["append_request_chain: 作业账中没有该件的任何所持追加请求"],
            candidate_range: nil
          )
        end

        resolved = request_records.map do |ledger_request|
          storage_record = storage.query_request(ledger_request["request_id"])
          [ledger_request, storage_record]
        end

        resolved.each do |ledger_request, storage_record|
          unless storage_record&.landed?
            state = storage_record.nil? ? "unknown_to_storage" : storage_record.status
            missing << "append_request:#{ledger_request["request_id"]}: 存储查询未确认落地 (status=#{state}, purpose=#{ledger_request["purpose"]})"
          end
        end

        request_records.each_cons(2) do |first, second|
          first_record = storage.query_request(first["request_id"])
          second_record = storage.query_request(second["request_id"])
          next unless first_record&.landed? && second_record&.landed?
          if second_record.offset != first_record.end_offset
            missing << "append_chain_gap: #{first["request_id"]} ends at #{first_record.end_offset} " \
                       "but #{second["request_id"]} lands at #{second_record.offset}"
          end
        end

        resolved.each do |ledger_request, storage_record|
          next unless storage_record&.landed?
          bytes = storage.read_at(storage_record.offset, storage_record.bytesize)
          actual_sha = bytes ? Digest::SHA256.hexdigest(bytes) : nil
          unless actual_sha == ledger_request["sha256"]
            missing << "append_content_hash:#{ledger_request["request_id"]}: 读回范围的 SHA-256 与追加前记录不符"
          end
        end

        header_ledger = request_records.find { |request| request["purpose"] == "local_header" }
        descriptor_ledger = request_records.find { |request| request["purpose"] == "data_descriptor" }
        payload_ledgers = request_records.select { |request| request["purpose"] == "payload" }

        missing << "local_header_request: 缺少本地文件头追加请求" unless header_ledger
        missing << "data_descriptor_request: 缺少数据描述符追加请求" unless descriptor_ledger
        missing << "payload_requests: 缺少正文追加请求" if payload_ledgers.empty?

        header_record = header_ledger && storage.query_request(header_ledger["request_id"])
        descriptor_record = descriptor_ledger && storage.query_request(descriptor_ledger["request_id"])
        payload_records = payload_ledgers.filter_map { |request| storage.query_request(request["request_id"]) }.select(&:landed?)

        candidate_range = if header_record&.landed? && resolved.last&.at(1)&.landed?
          { start: header_record.offset, end: resolved.last[1].end_offset }
        end

        header = nil
        if header_record&.landed?
          header_blob = storage.read_at(header_record.offset, header_record.bytesize)
          begin
            header = EntryProbe.parse_local_header(header_blob)
            evidence << "local_header=#{header.name}@#{header_record.offset}"
            unless header.name == item.archive_name
              missing << "entry_name_mismatch: 本地头名为 #{header.name.inspect}，来源单归档名为 #{item.archive_name.inspect}"
            end
            unless (header.flags & 0x0008) == 0x0008
              missing << "data_descriptor_flag_not_set: 本地头通用标志位缺少 bit 3 (数据描述符)"
            end
            unless header.method == 0
              missing << "storage_method_unsupported_for_digest_evidence: compression method=#{header.method}（本恢复路径只核对 stored 正文）"
            end
          rescue Error => e
            missing << "local_header_unparseable: #{e.message}"
          end
        end

        payload = +"".b
        payload_records.each do |record|
          chunk = storage.read_at(record.offset, record.bytesize)
          payload << chunk if chunk
        end
        evidence << "payload_bytes=#{payload.bytesize}"

        recomputed_crc = Zlib.crc32(payload)
        recomputed_digest = Digest::SHA256.hexdigest(payload)
        evidence << "crc32_recomputed=#{recomputed_crc}"
        evidence << "payload_sha256=#{recomputed_digest}"

        if item.digest && !item.digest.empty? && recomputed_digest != item.digest
          missing << "whole_item_digest_mismatch: 来源单摘要 #{item.digest}，读回正文实算 #{recomputed_digest}（长度巧合也不能收件）"
        end
        if item.size && payload.bytesize != item.size
          missing << "whole_item_size_mismatch: 来源单大小 #{item.size}，读回正文 #{payload.bytesize}"
        end

        descriptor = nil
        if descriptor_record&.landed?
          descriptor_blob = storage.read_at(descriptor_record.offset, descriptor_record.bytesize)
          begin
            descriptor = EntryProbe.parse_data_descriptor(descriptor_blob, payload.bytesize)
            evidence << "data_descriptor@#{descriptor_record.offset} crc32=#{descriptor[:crc32]}"
            if descriptor[:crc32] != recomputed_crc
              missing << "data_descriptor_crc32_mismatch: 描述符记录 #{descriptor[:crc32]}，正文实算 #{recomputed_crc}"
            end
            if descriptor[:compressed_size] != payload.bytesize
              missing << "data_descriptor_compressed_size_mismatch: 描述符 #{descriptor[:compressed_size]}，正文 #{payload.bytesize}"
            end
            if descriptor[:uncompressed_size] != payload.bytesize
              missing << "data_descriptor_uncompressed_size_mismatch: 描述符 #{descriptor[:uncompressed_size]}，正文 #{payload.bytesize}"
            end
          rescue Error => e
            missing << "data_descriptor_unparseable: #{e.message}"
          end
        end

        complete = missing.empty? && !header.nil? && !descriptor.nil? && !payload.empty?
        entry = if complete
          {
            archive_name: item.archive_name,
            local_header_offset: header_record.offset,
            header_size: header_record.bytesize,
            crc32: descriptor[:crc32],
            compressed_size: descriptor[:compressed_size],
            uncompressed_size: descriptor[:uncompressed_size],
            storage_mode: header.method,
            gp_flags: header.flags,
            mtime_epoch: item.mtime_epoch,
            data_descriptor_offset: descriptor_record.offset,
            data_descriptor_size: descriptor_record.bytesize,
            entry_end: descriptor_record.end_offset,
            payload_size: payload.bytesize,
            payload_sha256: recomputed_digest
          }
        end

        RecoveryAssessment.new(
          complete: complete,
          entry: entry,
          evidence: evidence,
          missing_evidence: missing.uniq,
          candidate_range: candidate_range
        )
      end
    end
  end
end
