# frozen_string_literal: true

module Zip
  module Package
    # Local models of the two receiving machines, operating only on the bytes
    # of a package.
    module Probes
      Hit = Struct.new(
        :machine, :name, :local_offset, :header_offset, :content,
        keyword_init: true
      )

      module_function

      # A machine: walk local headers forward from the first one, decode each
      # main name as CP437 and compare Unicode-case-folded. No extra fields
      # are consulted. First match wins.
      def probe_a(bytes, name)
        position = 0
        folded = Package.unicode_fold(name)
        while position + Reader::LOCAL_FIXED_SIZE <= bytes.bytesize
          record = Reader.local_header_at(bytes, position)
          return nil unless record

          if Package.unicode_fold(record.name_text) == folded
            return Hit.new(
              machine: :a,
              name: name,
              local_offset: record.offset,
              header_offset: record.offset,
              content: record.data
            )
          end

          position += record.header_size + record.compressed_size
        end
        nil
      end

      # B machine: walk central records in order. A usable 0x7075 (version 1,
      # CRC32 of the central main name, valid UTF-8 path) overrides the CP437
      # name. Comparison is case-sensitive; last match wins. The data comes
      # from that record's local header.
      def probe_b(bytes, name)
        central = Package.central_records(bytes)
        match = nil
        central.each do |record|
          match = record if record.b_path == name
        end
        return nil unless match

        local = Reader.local_header_at(bytes, match.local_offset)
        return nil unless local

        Hit.new(
          machine: :b,
          name: name,
          local_offset: match.local_offset,
          header_offset: local.offset,
          content: local.data
        )
      end
    end
  end
end
