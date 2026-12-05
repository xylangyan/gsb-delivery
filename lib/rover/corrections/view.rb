module Rover
  module Corrections
    # A published view that follows Rover's left-join fallback exactly:
    #
    #   matches = right rows with the same key
    #   no matches -> left values (right side absent)
    #   each match -> right_value || left_value
    #
    # Everything is addressed by original row numbers. Key groups are
    # interval sets, so a repeated key is never expanded into its cross
    # product. `state` may be a State (planned edits) or nil (as published).
    class View
      attr_reader :name, :left, :right, :on, :columns

      def initialize(name:, left:, right:, on: nil, columns: nil)
        @name = name.to_s
        @left = left
        @right = right
        pairs =
          if on.is_a?(Hash)
            on.map { |lk, rk| [lk.to_s, rk.to_s] }
          else
            on ||= left.keys & right.keys
            on = [on] unless on.is_a?(Array)
            on.map { |k| [k.to_s, k.to_s] }
          end
        raise ArgumentError, "No join keys" if pairs.empty?

        missing = pairs.map(&:first).reject { |k| left.include?(k) } +
                  pairs.map(&:last).reject { |k| right.include?(k) }
        raise ArgumentError, "Missing keys: #{missing.join(", ")}" if missing.any?

        @on = pairs
        @key_columns = pairs.flatten.uniq
        @columns =
          if columns
            columns.map(&:to_s)
          else
            (left.keys | right.keys) - @key_columns
          end
        @columns.each do |column|
          next if left.include?(column) || right.include?(column)

          raise ArgumentError, "Missing column: #{column}"
        end
        @left_groups = left.key_groups(pairs.map(&:first))
        @right_groups = right.key_groups(pairs.map(&:last))
      end

      def key_columns
        @key_columns
      end

      def key_columns_for(table)
        if table.name == left.name
          @on.map(&:first)
        elsif table.name == right.name
          @on.map(&:last)
        else
          []
        end
      end

      def business_columns
        @columns
      end

      def key_tuples
        (@left_groups.keys | @right_groups.keys)
      end

      def left_rows_for_tuple(tuple)
        @left_groups[tuple] || IntervalSet.empty
      end

      def right_rows_for_tuple(tuple)
        @right_groups[tuple] || IntervalSet.empty
      end

      def left_tuple(left_row)
        @on.map { |lk, _| left.value(left_row, lk) }
      end

      def right_tuple(right_row)
        @on.map { |_, rk| right.value(right_row, rk) }
      end

      def matching?(left_row, right_row)
        return false unless left_row.between?(0, left.size - 1)
        return true if right_row.nil?

        right_row.between?(0, right.size - 1) && left_tuple(left_row) == right_tuple(right_row)
      end

      def right_rows_for_left(left_row)
        right_rows_for_tuple(left_tuple(left_row))
      end

      def left_rows_for_right(right_row)
        left_rows_for_tuple(right_tuple(right_row))
      end

      # Read one published cell. `right_row: nil` addresses a left-join
      # no-match cell.
      def read(left_row, right_row, column, state: nil)
        column = column.to_s
        raise ArgumentError, "Missing business column: #{column}" unless @columns.include?(column)

        if right_row.nil?
          unless right_rows_for_left(left_row).empty?
            raise ArgumentError, "Left row #{left_row} has matching right rows"
          end
          has_value = left.include?(column)
          value = has_value ? value_at(state, left, left_row, column) : nil
          return DeliveredCell.new(
            view: name, left_row: left_row, right_row: nil, column: column,
            value: value,
            source: has_value ? left.name : nil,
            source_row: has_value ? left_row : nil
          )
        end
        raise ArgumentError, "Rows do not share the join key" unless matching?(left_row, right_row)

        left_value = left.include?(column) ? value_at(state, left, left_row, column) : nil
        right_value = right.include?(column) ? value_at(state, right, right_row, column) : nil

        if Corrections.truthy?(right_value)
          DeliveredCell.new(
            view: name, left_row: left_row, right_row: right_row, column: column,
            value: right_value, source: right.name, source_row: right_row
          )
        elsif left.include?(column)
          DeliveredCell.new(
            view: name, left_row: left_row, right_row: right_row, column: column,
            value: left_value, source: left.name, source_row: left_row
          )
        else
          DeliveredCell.new(
            view: name, left_row: left_row, right_row: right_row, column: column,
            value: nil, source: nil, source_row: nil
          )
        end
      end

      # Pairs delivering `value` for this column, grouped by the value.
      # Returned as a hash {value => Block}; nil keys cover no-right-column
      # cells.
      def delivery_blocks(column, state: nil)
        column = column.to_s
        raise ArgumentError, "Missing business column: #{column}" unless @columns.include?(column)

        result = {}
        add = ->(v, rect) { (result[v] ||= []) << rect }

        key_tuples.each do |tuple|
          lrows = left_rows_for_tuple(tuple)
          next if lrows.empty?

          rrows = right_rows_for_tuple(tuple)
          if rrows.empty?
            if left.include?(column)
              value_groups(state, left, column).each do |lv, rows|
                rows = rows.intersect(lrows)
                next if rows.empty?

                rows.ranges.each do |a, b|
                  add.call(lv, AtomicRect.new(left_from: a, left_to: b, right_from: -1, right_to: 0))
                end
              end
            else
              add.call(nil, AtomicRect.new(left_from: lrows.min, left_to: lrows.max,
                                           right_from: -1, right_to: 0))
            end
            next
          end

          if right.include?(column)
            value_groups(state, right, column).each do |rv, rows|
              rows = rows.intersect(rrows)
              next if rows.empty?

              if Corrections.truthy?(rv)
                rows.ranges.each do |a, b|
                  add.call(rv, AtomicRect.new(left_from: lrows.min, left_to: lrows.max,
                                              right_from: a, right_to: b))
                end
              elsif left.include?(column)
                left_groups = value_groups(state, left, column)
                left_groups.each do |lv, lrows2|
                  lrows2 = lrows2.intersect(lrows)
                  next if lrows2.empty?

                  rows.ranges.each do |a, b|
                    lrows2.ranges.each do |la, lb|
                      add.call(lv, AtomicRect.new(left_from: la, left_to: lb,
                                                  right_from: a, right_to: b))
                    end
                  end
                end
              else
                rows.ranges.each do |a, b|
                  add.call(nil, AtomicRect.new(left_from: lrows.min, left_to: lrows.max,
                                               right_from: a, right_to: b))
                end
              end
            end
          elsif left.include?(column)
            value_groups(state, left, column).each do |lv, lrows2|
              lrows2 = lrows2.intersect(lrows)
              next if lrows2.empty?

              rrows.ranges.each do |a, b|
                lrows2.ranges.each do |la, lb|
                  add.call(lv, AtomicRect.new(left_from: la, left_to: lb,
                                              right_from: a, right_to: b))
                end
              end
            end
          else
            add.call(nil, AtomicRect.new(left_from: lrows.min, left_to: lrows.max,
                                         right_from: rrows.min, right_to: rrows.max))
          end
        end
        result.transform_values { |rects| Block.new(rects) }
      end

      # Pairs whose delivered origin is `source` restricted to `rows`.
      def origin_blocks(source, rows, column, state: nil)
        column = column.to_s
        result = []
        if source == right.name
          selected = truthy_rows(state, right, column).intersect(rows)
          key_tuples.each do |tuple|
            lrows = left_rows_for_tuple(tuple)
            trows = right_rows_for_tuple(tuple).intersect(selected)
            next if lrows.empty? || trows.empty?

            trows.ranges.each do |a, b|
              result << AtomicRect.new(left_from: lrows.min, left_to: lrows.max,
                                       right_from: a, right_to: b)
            end
          end
        elsif source == left.name
          selected_left = rows.intersect(IntervalSet.all(left.size))
          falsey =
            if right.include?(column)
              falsey_rows(state, right, column)
            else
              IntervalSet.all(right.size)
            end
          key_tuples.each do |tuple|
            lrows = left_rows_for_tuple(tuple).intersect(selected_left)
            next if lrows.empty?

            trows = right_rows_for_tuple(tuple)
            if trows.empty?
              lrows.ranges.each do |a, b|
                result << AtomicRect.new(left_from: a, left_to: b, right_from: -1, right_to: 0)
              end
            else
              trows = trows.intersect(falsey)
              next if trows.empty?

              trows.ranges.each do |a, b|
                lrows.ranges.each do |la, lb|
                  result << AtomicRect.new(left_from: la, left_to: lb, right_from: a, right_to: b)
                end
              end
            end
          end
        else
          raise ArgumentError, "Unknown source: #{source}"
        end
        Block.new(result)
      end

      # Pairs whose delivered (value, origin) differs between two states.
      # Only edited rows are examined; untouched groups stay intervals.
      def affected_block(column, initial:, final:)
        column = column.to_s
        raise ArgumentError, "Missing business column: #{column}" unless @columns.include?(column)

        edited_left = edited_rows(final, left.name, column)
        edited_right = edited_rows(final, right.name, column)
        rects = []

        edited_left.each do |left_row|
          tuple = left_tuple(left_row)
          rrows = right_rows_for_tuple(tuple)
          left_changed = left.include?(column) &&
                         value_at(initial, left, left_row, column) != value_at(final, left, left_row, column)

          if rrows.empty?
            if left_changed
              rects << AtomicRect.new(left_from: left_row, left_to: left_row + 1,
                                      right_from: -1, right_to: 0)
            end
            next
          end

          if right.include?(column)
            untouched = rrows.subtract(edited_right)
            value_groups(initial, right, column).each do |rv, rows|
              rows = rows.intersect(untouched)
              next if rows.empty? || Corrections.truthy?(rv) || !left_changed

              rows.ranges.each do |a, b|
                rects << AtomicRect.new(left_from: left_row, left_to: left_row + 1,
                                        right_from: a, right_to: b)
              end
            end

            edited_right.each do |right_row|
              next unless rrows.include?(right_row)

              before = delivered_triple(column, left_row, right_row, initial)
              after = delivered_triple(column, left_row, right_row, final)
              if before != after
                rects << AtomicRect.new(left_from: left_row, left_to: left_row + 1,
                                        right_from: right_row, right_to: right_row + 1)
              end
            end
          elsif left_changed
            rrows.ranges.each do |a, b|
              rects << AtomicRect.new(left_from: left_row, left_to: left_row + 1,
                                      right_from: a, right_to: b)
            end
          end
        end

        edited_right.each do |right_row|
          tuple = right_tuple(right_row)
          lrows = left_rows_for_tuple(tuple).subtract(edited_left)
          next if lrows.empty?

          before_r = value_at(initial, right, right_row, column)
          after_r = value_at(final, right, right_row, column)
          before_t = [before_r, Corrections.truthy?(before_r)]
          after_t = [after_r, Corrections.truthy?(after_r)]
          next if before_t == after_t

          lrows.ranges.each do |a, b|
            rects << AtomicRect.new(left_from: a, left_to: b,
                                    right_from: right_row, right_to: right_row + 1)
          end
        end

        Block.new(rects)
      end

      def inspect
        "#<Rover::Corrections::View #{name} L=#{left.name} R=#{right.name} " \
          "on=#{@on.inspect} keys=#{@left_groups.size}>"
      end

      private

      def value_at(state, table, row, column)
        state ? state.value(table.name, row, column) : table.value(row, column)
      end

      def value_groups(state, table, column)
        state ? state.value_groups(table.name, column) : table.value_groups(column)
      end

      def truthy_rows(state, table, column)
        state ? state.truthy_rows(table.name, column) : table.truthy_rows(column)
      end

      def falsey_rows(state, table, column)
        state ? state.falsey_rows(table.name, column) : table.falsey_rows(column)
      end

      def edited_rows(state, source, column)
        rows = state.edits.keys.select { |s, _r, c| s == source.to_s && c == column.to_s }.map { |_s, r, _c| r }
        IntervalSet.new(rows.map { |r| [r, r + 1] })
      end

      def delivered_triple(column, left_row, right_row, state)
        rv = right.include?(column) ? value_at(state, right, right_row, column) : nil
        lv = left.include?(column) ? value_at(state, left, left_row, column) : nil
        if Corrections.truthy?(rv)
          [rv, right.name, right_row]
        elsif left.include?(column)
          [lv, left.name, left_row]
        else
          [nil, nil, nil]
        end
      end
    end
  end
end
