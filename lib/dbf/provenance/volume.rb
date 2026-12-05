# frozen_string_literal: true

module DBF
  module Provenance
    # One observed version (卷) of a ledger table: the physical rows of one
    # DBF snapshot, in file order, deletion flags included. Row numbers are
    # counted from zero and a deleted row still occupies its number until a
    # pack removes it.
    class Volume
      # One physical row. +signature+ is the row's raw field bytes, so rows
      # are compared exactly as stored; +deleted+ is the deletion flag,
      # which occupies a row of its own until the next pack.
      Row = Data.define(:deleted, :signature)

      attr_reader :name, :rows

      def initialize(name, rows)
        @name = name.to_s
        @rows = rows.map { |row| row.is_a?(Row) ? row : Row.new(*row) }.freeze
      end

      # Loads a volume from a DBF file. The file is opened read-only and is
      # never written back (原 DBF 不写).
      def self.from_dbf(path, name: nil)
        header_length = record_length = record_count = nil
        DBF::Table.open(path) do |table|
          header_length = table.header_length
          record_length = table.record_length
          record_count = table.record_count
        end
        rows = []
        File.open(path, 'rb') do |io|
          io.seek(header_length)
          record_count.times do
            cell = io.read(record_length)
            break unless cell && cell.bytesize == record_length

            rows << Row.new(cell.getbyte(0) == 0x2A, cell.byteslice(1, record_length - 1) || +'')
          end
        end
        new(name || File.basename(path.to_s, '.*'), rows)
      end

      def row_count
        rows.size
      end

      def signatures
        rows.map(&:signature)
      end
    end
  end
end
