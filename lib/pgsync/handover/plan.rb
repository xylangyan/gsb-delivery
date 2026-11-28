module PgSync
  module Handover
    # Value objects for the handover planner.
    # No database access happens here, so the planning logic is unit testable
    # without a running Postgres instance.

    # A foreign key constraint as seen from the referencing (child) table.
    class FkRef
      attr_accessor :name, :columns, :ref_schema, :ref_table, :ref_columns, :match_full, :deferrable

      def initialize(name:, columns:, ref_table:, ref_columns:, match_full:, deferrable:, ref_schema: "public")
        @name = name
        @columns = columns
        @ref_schema = ref_schema
        @ref_table = ref_table
        @ref_columns = ref_columns
        @match_full = match_full
        @deferrable = deferrable
      end

      # MATCH FULL foreign keys with more than one column can only be staged
      # with every column NULL at the same time.
      def full_group?
        match_full && columns.size > 1
      end
    end

    # One outgoing reference of a selected row.
    class Edge
      attr_accessor :fk, :target_row_id, :external

      def initialize(fk:, target_row_id:, external:)
        @fk = fk
        @target_row_id = target_row_id
        @external = external
      end

      def columns
        fk.columns
      end

      def resolved?
        external || !target_row_id.nil?
      end
    end

    # A selected source row together with the edges that leave it.
    class RowModel
      attr_accessor :id, :table, :key, :values, :edges

      def initialize(id:, table:, key:, values:, edges:)
        @id = id
        @table = table
        @key = key
        @values = values
        @edges = edges
      end
    end

    # A single statement against a business table inside a transaction.
    # kind is :insert or :update.
    # +stash_columns+ lists the cells written as NULL on an insert.
    # +fill_columns+ lists the cells restored to source values on an update.
    class Op
      attr_accessor :kind, :row_id, :stash_columns, :fill_columns

      def initialize(kind:, row_id:, stash_columns: [], fill_columns: [])
        @kind = kind
        @row_id = row_id
        @stash_columns = stash_columns
        @fill_columns = fill_columns
      end

      def row_count
        1
      end
    end

    CellRef = Struct.new(:table, :key, :column) do
      def to_s
        "#{table}(#{key.inspect}).#{column}"
      end
    end

    class TxPlan
      attr_accessor :index, :ops, :stashed_after

      def initialize(index:, ops:, stashed_after:)
        @index = index
        @ops = ops
        @stashed_after = stashed_after
      end

      def row_count
        ops.sum(&:row_count)
      end
    end

    class Plan
      attr_accessor :transactions, :cost, :row_limit

      def initialize(transactions:, cost:, row_limit:)
        @transactions = transactions
        @cost = cost
        @row_limit = row_limit
      end
    end

    class InfeasiblePlanError < PgSync::Error
      attr_reader :rows, :reasons

      def initialize(message, rows: [], reasons: [])
        @rows = rows
        @reasons = reasons
        super(message)
      end
    end
  end
end
