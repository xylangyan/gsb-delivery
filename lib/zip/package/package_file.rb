# frozen_string_literal: true

module Zip
  module Package
    # A written delivery package, verified using the same A/B rules the
    # receiving machines use. It exposes the hits needed by the acceptance
    # check (card key plus local-header offset).
    class PackageFile
      attr_reader :bytes

      def initialize(bytes)
        @bytes = bytes.to_s.b
        @central = Package.central_records(@bytes)
        @locals = Reader.local_records(@bytes)
        freeze
      end

      def central_records
        @central
      end

      def local_records
        @locals
      end

      def local_index
        @locals.each_with_index.to_h { |record, index| [record.offset, index] }
      end

      def a_lookup(name)
        Probes.probe_a(@bytes, name)
      end

      def b_lookup(name)
        Probes.probe_b(@bytes, name)
      end

      def entries
        @central.map do |record|
          {
            b_path: record.b_path,
            primary_name: record.name_text,
            local_offset: record.local_offset
          }
        end
      end
    end
  end
end
