# frozen_string_literal: true

require 'zlib'

module Zip
  module Package
    # Low-level parser for the subset used by delivery packages. Used by the
    # A/B probes and by package inspection so tests do not depend on the
    # writer to prove what the writer wrote.
    module Reader
      CENTRAL_FIXED_SIZE = ::Zip::CDIR_ENTRY_STATIC_HEADER_LENGTH
      LOCAL_FIXED_SIZE = ::Zip::LOCAL_ENTRY_STATIC_HEADER_LENGTH

      LocalRecord = Struct.new(
        :offset, :name, :flags, :method, :crc, :compressed_size, :size,
        :data, :header_size,
        keyword_init: true
      ) do
        def name_text
          Package.cp437_decode(name)
        end

        alias content data
      end

      CentralRecord = Struct.new(
        :offset, :name, :flags, :method, :crc, :compressed_size, :size,
        :extra, :local_offset, :comment,
        keyword_init: true
      ) do
        def name_text
          Package.cp437_decode(name)
        end

        def unicode_path
          Reader.unicode_path(self)
        end

        def b_path
          unicode_path || name_text
        end
      end

      module_function

      def parse(data)
        bytes = data.to_s.b
        central = central_records(bytes)
        locals = central.map { |record| local_header_at(bytes, record.local_offset) }
        { bytes: bytes, central: central, locals: locals }
      end

      def find_eocd(bytes)
        location = bytes.rindex([RawWriter::EOCD_SIGNATURE].pack('V'))
        return nil unless location

        comment_length = bytes[location + 20, 2].unpack1('v')
        location + 22 + comment_length <= bytes.bytesize ? location : nil
      end

      def central_records(bytes)
        eocd = find_eocd(bytes)
        raise VerificationError, 'No end-of-central-directory record found' unless eocd

        count, cd_size, cd_offset = bytes[eocd + 10, 10].unpack('vVV')
        if count == 0xFFFF || cd_size == 0xFFFFFFFF || cd_offset == 0xFFFFFFFF
          raise VerificationError, 'Zip64 central directories are not used by delivery packages'
        end

        parse_central(bytes, cd_offset, count)
      end

      def parse_central(bytes, offset, count)
        records = []
        position = offset
        count.times do
          if position + CENTRAL_FIXED_SIZE > bytes.bytesize
            raise VerificationError, 'Truncated central-directory record'
          end

          fields = bytes[position, CENTRAL_FIXED_SIZE].unpack('VCCvvvvvVVVvvvvvVV')
          unless fields[0] == RawWriter::CENTRAL_SIGNATURE
            raise VerificationError, 'Bad central-directory signature'
          end

          name_length = fields[11]
          extra_length = fields[12]
          comment_length = fields[13]
          name = bytes[position + CENTRAL_FIXED_SIZE, name_length]
          extra_at = position + CENTRAL_FIXED_SIZE + name_length
          extra = bytes[extra_at, extra_length]
          comment_at = extra_at + extra_length
          comment = bytes[comment_at, comment_length]
          records << CentralRecord.new(
            offset: position,
            name: name,
            flags: fields[3],
            method: fields[4],
            crc: fields[8],
            compressed_size: fields[9],
            size: fields[10],
            extra: extra,
            local_offset: fields[17],
            comment: comment
          )
          position = comment_at + comment_length
        end
        records
      end

      # Walks local headers from the start of the archive to the central
      # directory, in on-disk (delivery) order.
      def local_records(bytes)
        eocd = find_eocd(bytes)
        limit = eocd || bytes.bytesize
        records = []
        position = 0
        while position + LOCAL_FIXED_SIZE <= limit
          record = local_header_at(bytes, position)
          break unless record

          records << record
          position += record.header_size + record.compressed_size
        end
        records
      end

      def local_header_at(bytes, offset)
        return nil if offset.nil? || offset + LOCAL_FIXED_SIZE > bytes.bytesize

        fields = bytes[offset, LOCAL_FIXED_SIZE].to_s.unpack('VvvvvvVVVvv')
        return nil unless fields[0] == RawWriter::LOCAL_SIGNATURE

        name_length = fields[9]
        extra_length = fields[10]
        name = bytes[offset + LOCAL_FIXED_SIZE, name_length]
        data_offset = offset + LOCAL_FIXED_SIZE + name_length + extra_length
        LocalRecord.new(
          offset: offset,
          name: name,
          flags: fields[2],
          method: fields[3],
          crc: fields[6],
          compressed_size: fields[7],
          size: fields[8],
          data: bytes[data_offset, fields[7]],
          header_size: LOCAL_FIXED_SIZE + name_length + extra_length
        )
      end

      def unicode_path(record)
        return nil if record.extra.nil? || record.extra.empty?

        position = 0
        while position + 4 <= record.extra.bytesize
          identifier, length = record.extra[position, 4].unpack('vv')
          payload = record.extra[position + 4, length]
          break if payload.nil? || payload.bytesize != length

          if identifier == 0x7075
            version, name_crc, path = payload.unpack('CVa*')
            path = path.to_s.b
            return nil unless version == 1 && name_crc == Zlib.crc32(record.name)

            return Package.valid_utf8_path(path)
          end
          position += 4 + length
        end
        nil
      end
    end

    # Convenience wrapper used by probes and acceptance checks.
    def self.central_records(bytes)
      Reader.central_records(bytes.to_s.b)
    end
  end
end
