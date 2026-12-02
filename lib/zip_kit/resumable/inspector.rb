# frozen_string_literal: true

module ZipKit
  module Resumable
    # Read-only central-directory inspector for archives held in an
    # {AppendStorage}-like object (responds to `#size` and `#read_at`).
    #
    # It locates the EOCD (and, when needed, the ZIP64 EOCD record + locator),
    # walks the central directory and reports the *actual* local-header offset
    # of every entry, including the 64-bit offset carried by the ZIP64 extra.
    # The acceptance checks use it to prove that half-written bytes are skipped
    # and that every directory entry points at the real position of a valid
    # entry, even when that position is beyond 0xFFFFFFFF.
    class ArchiveInspector
      EOCD_SIGNATURE_BYTES = [EntryProbe::EOCD_SIGNATURE].pack("V").b
      ZIP64_LOCATOR_SIGNATURE_BYTES = [EntryProbe::ZIP64_LOCATOR_SIGNATURE].pack("V").b
      ZIP64_EOCD_SIGNATURE_BYTES = [EntryProbe::ZIP64_EOCD_SIGNATURE].pack("V").b

      EntryInfo = Struct.new(
        :name, :flags, :method, :crc32, :compressed_size, :uncompressed_size,
        :local_header_offset, :disk_start, :zip64, keyword_init: true
      )

      def self.read(storage)
        new(storage).read
      end

      def initialize(storage)
        @storage = storage
      end

      def read
        size = @storage.size
        scan_length = [size, 65_557].min
        tail_start = size - scan_length
        tail = @storage.read_at(tail_start, scan_length)
        raise Error, "Cannot read archive tail for central directory inspection" unless tail

        eocd_relative = tail.rindex(EOCD_SIGNATURE_BYTES)
        raise Error, "End of central directory record not found" unless eocd_relative
        eocd_offset = tail_start + eocd_relative
        eocd = parse_eocd(tail, eocd_relative)

        cdir_offset = eocd[:cdir_offset]
        cdir_size = eocd[:cdir_size]
        num_entries = eocd[:num_entries]
        zip64 = false

        if eocd[:zip64_required]
          locator_relative = tail.rindex(ZIP64_LOCATOR_SIGNATURE_BYTES)
          raise Error, "ZIP64 EOCD locator not found" unless locator_relative
          locator = parse_zip64_locator(tail, locator_relative)
          zip64_eocd = read_zip64_eocd(locator[:zip64_eocd_offset])
          cdir_offset = zip64_eocd[:cdir_offset]
          cdir_size = zip64_eocd[:cdir_size]
          num_entries = zip64_eocd[:num_entries]
          zip64 = true
        end

        entries = parse_central_directory(cdir_offset, num_entries)

        {
          cdir_offset: cdir_offset,
          cdir_size: cdir_size,
          eocd_offset: eocd_offset,
          zip64: zip64,
          num_entries: entries.length,
          entries: entries
        }
      end

      private

      def parse_eocd(blob, offset)
        signature = blob.byteslice(offset, 4).unpack1("V")
        raise Error, "Bad EOCD signature 0x%08X" % signature unless signature == EntryProbe::EOCD_SIGNATURE

        _disk, _cd_disk, entries_on_disk, total_entries = blob.byteslice(offset + 4, 8).unpack("vvvv")
        cdir_size = blob.byteslice(offset + 12, 4).unpack1("V")
        cdir_offset = blob.byteslice(offset + 16, 4).unpack1("V")
        comment_length = blob.byteslice(offset + 20, 2).unpack1("v")

        zip64_required = cdir_offset == EntryProbe::FOUR_BYTE_MAX_UINT ||
          cdir_size == EntryProbe::FOUR_BYTE_MAX_UINT ||
          total_entries == EntryProbe::TWO_BYTE_MAX_UINT

        {
          num_entries: total_entries,
          entries_on_disk: entries_on_disk,
          cdir_size: cdir_size,
          cdir_offset: cdir_offset,
          comment_length: comment_length,
          zip64_required: zip64_required
        }
      end

      def parse_zip64_locator(blob, offset)
        signature = blob.byteslice(offset, 4).unpack1("V")
        raise Error, "Bad ZIP64 locator signature" unless signature == EntryProbe::ZIP64_LOCATOR_SIGNATURE
        _disk = blob.byteslice(offset + 4, 4).unpack1("V")
        zip64_eocd_offset = blob.byteslice(offset + 8, 8).unpack1("Q<")
        _total_disks = blob.byteslice(offset + 16, 4).unpack1("V")
        { zip64_eocd_offset: zip64_eocd_offset }
      end

      def read_zip64_eocd(offset)
        record = @storage.read_at(offset, 56)
        raise Error, "Cannot read ZIP64 EOCD record at #{offset}" unless record && record.bytesize == 56
        signature = record.byteslice(0, 4).unpack1("V")
        raise Error, "Bad ZIP64 EOCD signature" unless signature == EntryProbe::ZIP64_EOCD_SIGNATURE

        _record_size = record.byteslice(4, 8).unpack1("Q<")
        _version_made_by = record.byteslice(12, 2).unpack1("v")
        _version_needed = record.byteslice(14, 2).unpack1("v")
        _disk = record.byteslice(16, 4).unpack1("V")
        _cd_disk = record.byteslice(20, 4).unpack1("V")
        entries_on_disk = record.byteslice(24, 8).unpack1("Q<")
        total_entries = record.byteslice(32, 8).unpack1("Q<")
        cdir_size = record.byteslice(40, 8).unpack1("Q<")
        cdir_offset = record.byteslice(48, 8).unpack1("Q<")

        {
          num_entries: total_entries,
          entries_on_disk: entries_on_disk,
          cdir_size: cdir_size,
          cdir_offset: cdir_offset
        }
      end

      def parse_central_directory(cdir_offset, num_entries)
        entries = []
        position = cdir_offset
        num_entries.times do
          fixed = @storage.read_at(position, 46)
          raise Error, "Cannot read central directory header at #{position}" unless fixed && fixed.bytesize == 46

          signature = fixed.byteslice(0, 4).unpack1("V")
          raise Error, "Bad central directory signature at #{position}: 0x%08X" % signature unless signature == EntryProbe::CD_SIGNATURE

          flags = fixed.byteslice(8, 2).unpack1("v")
          method = fixed.byteslice(10, 2).unpack1("v")
          crc32 = fixed.byteslice(16, 4).unpack1("V")
          compressed_size_32 = fixed.byteslice(20, 4).unpack1("V")
          uncompressed_size_32 = fixed.byteslice(24, 4).unpack1("V")
          name_length = fixed.byteslice(28, 2).unpack1("v")
          extra_length = fixed.byteslice(30, 2).unpack1("v")
          comment_length = fixed.byteslice(32, 2).unpack1("v")
          disk_start_32 = fixed.byteslice(34, 2).unpack1("v")
          local_offset_32 = fixed.byteslice(42, 4).unpack1("V")

          name = @storage.read_at(position + 46, name_length)
          extra = @storage.read_at(position + 46 + name_length, extra_length) || +"".b
          zip64_fields = parse_central_zip64_extra(extra,
            uncompressed_size_32: uncompressed_size_32,
            compressed_size_32: compressed_size_32,
            local_offset_32: local_offset_32,
            disk_start_32: disk_start_32)

          entries << EntryInfo.new(
            name: name,
            flags: flags,
            method: method,
            crc32: crc32,
            compressed_size: zip64_fields[:compressed_size] || compressed_size_32,
            uncompressed_size: zip64_fields[:uncompressed_size] || uncompressed_size_32,
            local_header_offset: zip64_fields[:local_header_offset] || local_offset_32,
            disk_start: zip64_fields[:disk_start] || disk_start_32,
            zip64: !zip64_fields.empty?
          )

          position += 46 + name_length + extra_length + comment_length
        end
        entries
      end

      # Central-directory ZIP64 extra fields are present only for the fields
      # whose 32-bit header values carry the 0xFFFFFFFF / 0xFFFF sentinels.
      def parse_central_zip64_extra(extra, uncompressed_size_32:, compressed_size_32:,
                                    local_offset_32:, disk_start_32:)
        fields = {}
        EntryProbe.parse_extra_blocks(extra).each do |block|
          next unless block[:tag] == EntryProbe::ZIP64_EXTRA_TAG
          data = block[:data]
          cursor = 0
          if uncompressed_size_32 == EntryProbe::FOUR_BYTE_MAX_UINT
            fields[:uncompressed_size] = data.byteslice(cursor, 8).unpack1("Q<")
            cursor += 8
          end
          if compressed_size_32 == EntryProbe::FOUR_BYTE_MAX_UINT
            fields[:compressed_size] = data.byteslice(cursor, 8).unpack1("Q<")
            cursor += 8
          end
          if local_offset_32 == EntryProbe::FOUR_BYTE_MAX_UINT
            fields[:local_header_offset] = data.byteslice(cursor, 8).unpack1("Q<")
            cursor += 8
          end
          if disk_start_32 == EntryProbe::TWO_BYTE_MAX_UINT
            fields[:disk_start] = data.byteslice(cursor, 4).unpack1("V")
          end
        end
        fields
      end
    end
  end
end
