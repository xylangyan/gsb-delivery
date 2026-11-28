module PgSync
  module Handover
    # Database-agnostic description of the selected rows and everything the
    # planner must know about their constraints. Built by Introspector from
    # pg_catalog, which keeps Planner free of SQL.
    class Model
      # rows: Array<RowModel>
      # not_null: Hash<table_name, Array<column>>
      # hard_groups: Hash<table_name, Array<Array<column>>>  (CHECK that forbids NULLs)
      # max_null_checks: Hash<table_name, Array<{columns:, max:}>>
      def initialize(rows:, not_null:, hard_groups:, max_null_checks:, primary_keys:)
        @rows = rows
        @not_null = not_null
        @hard_groups = hard_groups
        @max_null_checks = max_null_checks
        @primary_keys = primary_keys
        @row_index = rows.each_with_object({}) { |row, memo| memo[row.id] = row }
      end

      attr_reader :rows, :not_null, :hard_groups, :max_null_checks, :primary_keys

      def row(id)
        @row_index[id]
      end

      def not_null_columns(table)
        @not_null[table] || []
      end

      def hard_not_null_groups(table)
        @hard_groups[table] || []
      end

      def max_null_checks_for(table)
        @max_null_checks[table] || []
      end

      # An outgoing reference can only be staged as NULL when every one of its
      # columns is nullable and no CHECK forbids that NULL.
      def stashable_edge?(row, edge)
        columns = edge.columns
        return false if (not_null_columns(row.table) & columns).any?
        return false if hard_not_null_groups(row.table).any? { |group| (group & columns).any? }
        true
      end

      def selected_row?(row_id)
        @row_index.key?(row_id)
      end
    end
  end
end
