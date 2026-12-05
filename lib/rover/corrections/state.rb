module Rover
  module Corrections
    # An immutable original-table state under a set of planned edits.
    # Value groups stay interval sets; only edited rows move between
    # groups, so applying a few corrections never rebuilds the table or
    # walks the joined rows.
    class State
      attr_reader :sources, :edits

      def initialize(sources, edits = [])
        @sources = sources.is_a?(Hash) ? sources : sources.to_h { |s| [s.name, s] }
        @edits = {}
        @groups = {}
        @truthy = {}
        @falsey = {}
        edits.each { |edit| add_edit(edit) }
      end

      def add_edit(edit)
        key = edit.key
        existing = @edits[key]
        if existing && existing.new_value != edit.new_value
          raise ArgumentError, "Conflicting edits for #{key.inspect}"
        end

        @edits[key] = edit
        @groups.clear
        @truthy.clear
        @falsey.clear
        self
      end

      def edit_for(source, row, column)
        @edits[[source.to_s, row, column.to_s]]
      end

      def edited?(source, row, column)
        @edits.key?([source.to_s, row, column.to_s])
      end

      def edited_rows(source, column)
        @edits.each_key.select { |s, _r, c| s == source.to_s && c == column.to_s }.map { |_s, r, _c| r }
      end

      def edited_sources_columns
        @edits.keys.map { |s, _r, c| [s, c] }.uniq
      end

      def value(source, row, column)
        column = column.to_s
        edit = edit_for(source, row, column)
        return edit.new_value if edit

        @sources.fetch(source.to_s).value(row, column)
      end

      def value_groups(source, column)
        source = source.to_s
        column = column.to_s
        cached = @groups[[source, column]]
        return cached if cached

        groups = @sources.fetch(source).value_groups(column).transform_values(&:ranges)
        groups = groups.to_h { |v, ranges| [v, IntervalSet.new(ranges)] }
        column_edits = @edits.select do |(s, _r, c)|
          s == source && c == column
        end

        column_edits.each do |(_s, row, _c), edit|
          old_value = @sources.fetch(source).value(row, column)
          next if old_value == edit.new_value

          old_set = groups[old_value]
          if old_set
            reduced = old_set.subtract(IntervalSet.single(row))
            if reduced.empty?
              groups.delete(old_value)
            else
              groups[old_value] = reduced
            end
          end
          groups[edit.new_value] = (groups[edit.new_value] || IntervalSet.empty).union(IntervalSet.single(row))
        end
        @groups[[source, column]] = groups
      end

      def rows_with_value(source, column, expected)
        value_groups(source, column).fetch(expected, IntervalSet.empty)
      end

      def truthy_rows(source, column)
        source = source.to_s
        column = column.to_s
        cached = @truthy[[source, column]]
        return cached if cached

        result = IntervalSet.empty
        value_groups(source, column).each do |value, rows|
          result = result.union(rows) if Corrections.truthy?(value)
        end
        @truthy[[source, column]] = result
      end

      def falsey_rows(source, column)
        source = source.to_s
        column = column.to_s
        cached = @falsey[[source, column]]
        return cached if cached

        @falsey[[source, column]] =
          IntervalSet.all(@sources.fetch(source).size).subtract(truthy_rows(source, column))
      end
    end
  end
end
