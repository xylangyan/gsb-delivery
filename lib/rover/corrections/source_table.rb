module Rover
  module Corrections
    # A published original table. Row numbers are stable 0-based offsets in
    # the table's original order; joins never renumber them.
    #
    # Group indexes are built once per column or key tuple and stored as
    # interval sets, so a key repeated on tens of thousands of rows costs
    # one range instead of one range per row.
    class SourceTable
      attr_reader :name, :columns

      def initialize(name:, data:)
        @name = name.to_s
        @columns = data.to_h.transform_keys(&:to_s)
        @columns.each_value { |v| v.each_with_index { |x, i| x.freeze if x.is_a?(String) }; v.freeze }
        @key_group_cache = {}
        @value_group_cache = {}
        @truthy_cache = {}
        @falsey_cache = {}
        sizes = @columns.values.map(&:size).uniq
        raise ArgumentError, "Different sizes: #{sizes}" if sizes.size > 1
      end

      def size
        @columns.values.first&.size || 0
      end
      alias_method :count, :size

      def keys
        @columns.keys
      end

      def include?(column)
        @columns.key?(column.to_s)
      end

      def value(row, column)
        column = column.to_s
        values = @columns[column]
        raise KeyError, "Missing column: #{column}" unless values

        values[row]
      end

      def values(column)
        column = column.to_s
        result = @columns[column]
        raise KeyError, "Missing column: #{column}" unless result

        result
      end

      # Rows grouped by a tuple of join-key columns.
      def key_groups(key_columns)
        key_columns = key_columns.map(&:to_s)
        cached = @key_group_cache[key_columns]
        return cached if cached

        built = Hash.new { |h, k| h[k] = [] }
        size.times do |row|
          built[key_columns.map { |c| value(row, c) }] << row
        end
        @key_group_cache[key_columns] = built.transform_values do |rows|
          IntervalSet.new(rows.map { |r| [r, r + 1] })
        end
      end

      def rows_with_value(column, expected)
        value_groups(column).fetch(expected, IntervalSet.empty)
      end

      def value_groups(column)
        column = column.to_s
        cached = @value_group_cache[column]
        return cached if cached

        built = Hash.new { |h, k| h[k] = [] }
        values(column).each_with_index { |v, row| built[v] << row }
        @value_group_cache[column] = built.transform_values do |rows|
          IntervalSet.new(rows.map { |r| [r, r + 1] })
        end
      end

      def truthy_rows(column)
        column = column.to_s
        @truthy_cache[column] ||= begin
          rows = []
          values(column).each_with_index { |v, row| rows << row if Corrections.truthy?(v) }
          IntervalSet.new(rows.map { |r| [r, r + 1] })
        end
      end

      def falsey_rows(column)
        column = column.to_s
        @falsey_cache[column] ||= IntervalSet.all(size).subtract(truthy_rows(column))
      end

      # Plain hash form, useful for building an equivalent Rover frame
      # or handing the table to a receipt.
      def to_h
        @columns.transform_values(&:dup)
      end

      def inspect
        "#<Rover::Corrections::SourceTable #{@name} rows=#{size}>"
      end
    end
  end
end
