require "json"

module PgSync
  module Handover
    # Persists the chosen plan so a rerun can reconnect and resume from the
    # correct transaction boundary instead of recomputing a different plan.
    class Manifest
      FILENAME = ".pgsync_handover.json"

      attr_reader :data

      def initialize(data)
        @data = data
      end

      def self.path(directory = Dir.pwd)
        File.join(directory, FILENAME)
      end

      def self.load(file)
        new(JSON.parse(File.read(file)))
      end

      def save(file)
        File.write(file, JSON.pretty_generate(@data))
      end

      def run_id
        @data["run_id"]
      end

      def row_limit
        @data["row_limit"]
      end

      def cost
        @data["cost"]
      end

      def transactions
        @data["transactions"]
      end

      def rows
        @data["rows"]
      end

      # Builds a manifest from a Model plus the planned transactions.
      def self.from(model, plan)
        rows = model.rows.map do |row|
          {
            "id" => row.id,
            "table" => row.table,
            "key" => row.key,
            "values" => json_values(row.values)
          }
        end

        transactions = plan.transactions.map do |tx|
          {
            "index" => tx.index,
            "row_count" => tx.row_count,
            "ops" => tx.ops.map { |op| serialize_op(model, op) },
            "stashed_after" => tx.stashed_after.map { |cell| serialize_cell(cell) }
          }
        end

        new(
          "run_id" => "handover-#{Time.now.utc.strftime("%Y%m%d%H%M%S")}-#{rand(1_000_000)}",
          "row_limit" => plan.row_limit,
          "cost" => plan.cost,
          "rows" => rows,
          "transactions" => transactions
        )
      end

      def self.serialize_op(model, op)
        row = model.row(op.row_id)
        payload = {
          "kind" => op.kind.to_s,
          "table" => row.table,
          "key" => row.key,
          "row_id" => op.row_id
        }
        payload["stash_columns"] = op.stash_columns if op.stash_columns.any?
        payload["fill_columns"] = op.fill_columns if op.fill_columns.any?
        payload
      end

      def self.serialize_cell(cell)
        {"table" => cell.table, "key" => cell.key, "column" => cell.column}
      end

      def self.json_values(values)
        values.each_with_object({}) do |(column, value), memo|
          memo[column] = value
        end
      end
    end
  end
end
