module Rover
  module Corrections
    # One published cell, addressed by the original left/right row numbers
    # that were actually paired. `source`/`source_row` report the original
    # cell that supplied the value under Rover's `right || left` fallback.
    DeliveredCell = Struct.new(
      :view, :left_row, :right_row, :column, :value, :source, :source_row,
      keyword_init: true
    ) do
      def contributed?
        !source.nil?
      end

      def origin
        return nil unless contributed?

        OriginalCell.new(source: source, row: source_row, column: column)
      end

      def to_h
        {
          view: view,
          left_row: left_row,
          right_row: right_row,
          column: column,
          value: value,
          source: source,
          source_row: source_row
        }
      end
    end

    # An original business cell, never a joined output cell.
    OriginalCell = Struct.new(:source, :row, :column, keyword_init: true) do
      def to_h
        {source: source, row: row, column: column}
      end
    end

    # An explicit correction for one published view cell. `origins`, when
    # given, limits which original cells may be registered as the new
    # contributor; equal-valued cells outside that list cannot stand in.
    Request = Struct.new(
      :view, :left_row, :right_row, :column, :value, :origins,
      keyword_init: true
    ) do
      def label
        "#{view}[L#{left_row}/R#{right_row}].#{column}"
      end

      def to_h
        {
          view: view,
          left_row: left_row,
          right_row: right_row,
          column: column,
          value: value,
          origins: origins&.map(&:to_h)
        }
      end
    end

    # A signed delivered scope. Every published pair in `scope` must keep
    # `value`. When `origin_source`/`origin_rows` are present, every pair
    # must also be supplied by one of those original cells; those cells
    # may not be edited, even to the same value.
    SignedCell = Struct.new(
      :view, :column, :value, :scope, :origin_source, :origin_rows,
      keyword_init: true
    ) do
      def origin_locked?
        !origin_source.nil?
      end

      # A signed origin plus a different signed value cannot both hold
      # for the same scope.
      def origin_value_conflict?(requested_value)
        origin_locked? && !value.nil? && value != requested_value
      end

      def to_h
        {
          kind: :cell,
          view: view,
          column: column,
          value: value,
          scope: scope.to_h,
          origin_source: origin_source,
          origin_rows: origin_rows&.to_s
        }
      end
    end

    # An original cell range signed as the contribution itself. Editing
    # any of these cells is forbidden.
    SignedOrigin = Struct.new(:source, :column, :rows, keyword_init: true) do
      def to_h
        {kind: :origin, source: source, column: column, rows: rows.to_s}
      end
    end

    # Permission to change one original cell range to `value` at `cost`.
    # A request may only be met by cells covered here, and a cell repeated
    # in several views remains one original cell with one fee.
    Allowance = Struct.new(:source, :column, :rows, :value, :cost, keyword_init: true) do
      def covers?(row)
        rows.include?(row)
      end

      def to_h
        {source: source, column: column, rows: rows.to_s, value: value, cost: cost}
      end
    end

    # A concrete edit of one original business cell.
    Edit = Struct.new(:source, :row, :column, :old_value, :new_value, :cost, keyword_init: true) do
      def key
        [source, row, column]
      end

      def to_h
        {source: source, row: row, column: column, from: old_value, to: new_value, cost: cost}
      end
    end

    def self.truthy?(value)
      !(value.nil? || value == false)
    end
  end
end
