# frozen_string_literal: true

module DBF
  module Audit
    # Reads L (logical) columns straight from the record bytes. The ordinary
    # DBF::ColumnType::Boolean cast maps both a recorded failure (F/N) and a
    # blank cell to Ruby false; the audit trail must keep those apart, since a
    # blank only means that no conclusion was written for that checkpoint.
    module LogicalCell
      TRUE_BYTES = [84, 116, 89, 121].freeze # T t Y y
      FALSE_BYTES = [70, 102, 78, 110].freeze # F f N n

      # Maps one raw logical byte to :true, :false, or :blank. Anything other
      # than the documented true/false bytes, including a space (32) or question
      # mark (63), is treated as "no conclusion recorded".
      def self.state(byte)
        return :true if TRUE_BYTES.include?(byte)
        return :false if FALSE_BYTES.include?(byte)

        :blank
      end

      # Ordered indexes of the table's logical columns.
      def self.logical_column_indexes(table)
        table.columns.each_index.select { |index| table.columns[index].type == 'L' }
      end

      # Reads logical gate +gate_index+ (0-based among the table's logical
      # columns) of record +row_index+ without the boolean type cast.
      #
      # @return [Symbol] :true, :false, or :blank
      def self.read(table, row_index, gate_index)
        indexes = logical_column_indexes(table)
        column_index = indexes.fetch(gate_index) do
          raise DBF::Error, "logical gate #{gate_index} does not exist"
        end
        body = table.raw_record(row_index)
        raise DBF::Error, "record #{row_index} is deleted or missing" if body.nil?

        column = table.columns[column_index]
        raw = body.byteslice(table.column_offsets[column_index], column.length)
        state(raw&.getbyte(0))
      end

      # Explains why the ordinary boolean read returned false for a cell:
      # :recorded_false means the byte itself is F/N, :blank means the cell
      # held no conclusion and the false came from the blank-value cast.
      def self.false_reason(table, row_index, gate_index)
        read(table, row_index, gate_index) == :false ? :recorded_false : :blank
      end
    end
  end
end
