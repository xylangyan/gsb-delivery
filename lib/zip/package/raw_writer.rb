# frozen_string_literal: true

require 'zlib'

module Zip
  module Package
    # Writes the exact on-disk shape the hand-off requires: one local header
    # per delivered card, then a separately ordered central directory.
    #
    # Every entry is STORE (uncompressed), unencrypted, and carries sizes and
    # CRC in its local header. Names are CP437 bytes in both headers, with
    # the EFS (UTF-8) general-purpose flag cleared. The central record for an
    # assignment may carry a 0x7075 Unicode Path extra field; the local
    # header never does.
    class RawWriter
      LOCAL_SIGNATURE = ::Zip::LOCAL_ENTRY_SIGNATURE
      CENTRAL_SIGNATURE = ::Zip::CENTRAL_DIRECTORY_ENTRY_SIGNATURE
      LOCAL_HEADER_SIZE = ::Zip::LOCAL_ENTRY_STATIC_HEADER_LENGTH
      CENTRAL_HEADER_SIZE = ::Zip::CDIR_ENTRY_STATIC_HEADER_LENGTH
      EOCD_SIGNATURE = 0x06054b50
      VERSION_NEEDED = 10
      VERSION_MADE_BY = 20
      INTERNAL_ATTRIBUTES = 1
      EXTERNAL_ATTRIBUTES = 0o100644 << 16
      FIXED_TIME = 0
      FIXED_DATE = 0x0021

      EntryRecord = Struct.new(
        :assignment, :name, :local_offset, :local_header_size, :content, :crc,
        keyword_init: true
      ) do
        def b_path
          assignment.b_path
        end
      end

      attr_reader :records, :central_records

      def initialize(output)
        @output = output
        @records = {}
        @central_records = []
        @position = 0
      end

      # Writes the local headers and payloads in the given (delivery) order.
      def write_locals(assignments)
        assignments.each { |assignment| write_local(assignment) }
      end

      # Records the central-directory (hand-off) order. The records are
      # written by #finish, after all local data, so their order can differ
      # from local order.
      def write_central(assignments)
        @central_records = assignments
      end

      def finish
        cd_offset = @position
        @central_records.each { |assignment| write_central_entry(assignment) }
        cd_size = @position - cd_offset
        write_eocd(cd_offset, cd_size)
        @output
      end

      private

      def write_local(assignment)
        name = assignment.primary_bytes
        content = assignment.content
        crc = Zlib.crc32(content)
        offset = @position
        header = [
          LOCAL_SIGNATURE,
          VERSION_NEEDED,
          0,
          0,
          FIXED_TIME,
          FIXED_DATE,
          crc,
          content.bytesize,
          content.bytesize,
          name.bytesize,
          0
        ].pack('VvvvvvVVVvv')
        emit(header)
        emit(name)
        emit(content)
        @records[assignment.key] = EntryRecord.new(
          assignment: assignment,
          name: name,
          local_offset: offset,
          local_header_size: header.bytesize + name.bytesize,
          content: content,
          crc: crc
        )
      end

      def central_extras(record)
        path = Package.utf8_path_bytes(record.b_path)
        crc = Zlib.crc32(record.name)
        payload = [1, crc, path].pack('CV') << path
        [0x7075, payload.bytesize].pack('vv') << payload
      end

      def write_central_entry(record_or_assignment)
        record =
          if record_or_assignment.kind_of?(EntryRecord)
            record_or_assignment
          else
            @records.fetch(record_or_assignment.key)
          end
        extra = central_extras(record)
        header = [
          CENTRAL_SIGNATURE,
          VERSION_MADE_BY,
          0,
          VERSION_NEEDED,
          0,
          0,
          FIXED_TIME,
          FIXED_DATE,
          record.crc,
          record.content.bytesize,
          record.content.bytesize,
          record.name.bytesize,
          extra.bytesize,
          0,
          0,
          INTERNAL_ATTRIBUTES,
          EXTERNAL_ATTRIBUTES,
          record.local_offset
        ].pack('VCCvvvvvVVVvvvvvVV')
        emit(header)
        emit(record.name)
        emit(extra)
      end

      def write_eocd(cd_offset, cd_size)
        emit [
          EOCD_SIGNATURE,
          0,
          0,
          @central_records.size,
          @central_records.size,
          cd_size,
          cd_offset,
          0
        ].pack('VvvvvVVv')
      end

      def emit(bytes)
        @output.write(bytes)
        @position += bytes.bytesize
        bytes
      end
    end
  end
end
