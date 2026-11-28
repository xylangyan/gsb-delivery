module PgSync
  module Handover
    # Executes a planned handover against the destination, preserving all
    # database checks and triggers, and resumes from the right transaction
    # boundary after a disconnect.
    class Runner
      include PgSync::Utils

      class StateMismatch < PgSync::Error; end

      def initialize(destination:, manifest:, tasks:)
        @destination = destination
        @manifest = manifest
        @tasks = tasks
        @tables = tasks.each_with_object({}) { |task, memo| memo[task.table.name] = task.table }
        @primary_keys = tasks.each_with_object({}) { |task, memo| memo[task.table.name] = task.to_primary_key }
        @columns = tasks.each_with_object({}) { |task, memo| memo[task.table.name] = task.shared_fields }
      end

      # Dry-runs the whole plan in one rolled-back transaction so every
      # statement sees the same cumulative state as the real commits. Checks
      # and triggers still run, but nothing persists.
      def verify_plan
        @destination.transaction do
          @destination.execute("SET CONSTRAINTS ALL DEFERRED")
          @manifest.transactions.each do |tx|
            tx["ops"].each { |op| apply_op(op) }
          end
          # validate all deferred constraints at the final post-commit state
          @destination.execute("SET CONSTRAINTS ALL IMMEDIATE")
          raise PgSync::Error, "rollback marker"
        end
        true
      rescue PgSync::Error => e
        raise unless e.message == "rollback marker"
        true
      end

      # Returns the index of the last committed transaction, or -1.
      def resume_index
        actual = current_state
        boundaries = expected_boundaries

        match = nil
        boundaries.each_with_index do |expected, index|
          match = index - 1 if states_equal?(expected, actual)
        end

        if match.nil?
          raise StateMismatch, mismatch_message(actual, boundaries)
        end
        match
      end

      def execute(start_index: nil)
        start = start_index.nil? ? resume_index + 1 : start_index
        return [] if start >= @manifest.transactions.size

        executed = []
        @manifest.transactions.each do |tx|
          next if tx["index"] < start

          @destination.transaction do
            @destination.execute("SET CONSTRAINTS ALL DEFERRED")
            tx["ops"].each { |op| apply_op(op) }
          end

          audit_commit(tx)
          executed << tx
        end
        executed
      end

      # Cells currently NULL in place of a non-NULL source value.
      def open_deficiencies
        deficiencies = []
        rows_by_table.each do |table_name, rows|
          existing = fetch_rows(table_name, rows.map { |r| r["key"] })
          rows.each do |row|
            current = existing.find { |db_row| key_match?(table_name, db_row, row["key"]) }
            next unless current
            row["values"].each do |column, source_value|
              deficiencies << CellRef.new(table_name, row["key"], column) if current[column].nil? && !source_value.nil?
            end
          end
        end
        deficiencies
      end

      # Pre-flight: a brand-new handover must not find any selected key in the
      # destination, since an INSERT would otherwise collide with unknown data.
      def guard_no_unexpected_rows
        offenders = []
        rows_by_table.each do |table_name, rows|
          existing = fetch_rows(table_name, rows.map { |r| r["key"] })
          rows.each do |row|
            current = existing.find { |db_row| key_match?(table_name, db_row, row["key"]) }
            offenders << "#{table_name}(#{row["key"].inspect})" if current
          end
        end
        raise StateMismatch, "Selected rows already exist in the destination: #{offenders.join(", ")}" if offenders.any?
        true
      end

      # Final gate: every selected row exists and matches its source values.
      def assert_complete!
        mismatches = []
        rows_by_table.each do |table_name, rows|
          existing = fetch_rows(table_name, rows.map { |r| r["key"] })
          rows.each do |row|
            current = existing.find { |db_row| key_match?(table_name, db_row, row["key"]) }
            if current.nil?
              mismatches << "#{table_name}(#{row["key"].inspect}) is missing"
              next
            end
            row["values"].each do |column, source_value|
              mismatches << "#{table_name}(#{row["key"].inspect}).#{column} differs from source" unless values_equal?(current[column], source_value)
            end
          end
        end
        raise StateMismatch, "Handover did not converge to source values: #{mismatches.join("; ")}" if mismatches.any?
        true
      end

      private

      def values_equal?(actual, expected)
        actual == expected || actual.to_s == expected.to_s
      end

      def apply_op(op)
        table = @tables.fetch(op["table"])
        row = manifest_row(op["row_id"])

        case op["kind"]
        when "insert"
          insert_op(table, row, op["stash_columns"] || [])
        when "update"
          update_op(table, row, op["fill_columns"] || [])
        else
          raise PgSync::Error, "Unknown operation: #{op["kind"].inspect}"
        end
      end

      def insert_op(table, row, stash_columns)
        columns = @columns.fetch(table.name)
        params = []
        values = columns.map do |column|
          params << (stash_columns.include?(column) ? nil : row["values"][column])
          "$#{params.size}"
        end
        column_list = columns.map { |c| quote_ident(c) }.join(", ")
        @destination.execute(
          "INSERT INTO #{quote_ident_full(table)} (#{column_list}) VALUES (#{values.join(", ")})",
          params
        )
      end

      def update_op(table, row, fill_columns)
        params = []
        assignments = fill_columns.map do |column|
          params << row["values"][column]
          "#{quote_ident(column)} = $#{params.size}"
        end
        pk_where = primary_key_clause(table.name, row["key"], params)
        @destination.execute(
          "UPDATE #{quote_ident_full(table)} SET #{assignments.join(", ")} WHERE #{pk_where}",
          params
        )
      end

      def primary_key_clause(table_name, key, params)
        @primary_keys.fetch(table_name).map do |column|
          params << key[column]
          "#{quote_ident(column)} = $#{params.size}"
        end.join(" AND ")
      end

      def audit_commit(tx)
        expected = tx["stashed_after"].map { |cell| CellRef.new(cell["table"], cell["key"], cell["column"]) }
        actual = open_deficiencies
        missing = expected - actual
        unexpected = actual - expected
        return if missing.empty? && unexpected.empty?

        raise PgSync::Error,
          "Post-commit deficiencies diverge from plan in transaction #{tx["index"] + 1}: " \
          "missing #{missing.map(&:to_s).inspect}, unexpected #{unexpected.map(&:to_s).inspect}"
      end

      # Snapshot of every selected row: nil means absent, otherwise the set of
      # columns whose value is currently NULL even though the source value is
      # not NULL (a real deficiency).
      def current_state
        state = {}
        rows_by_table.each do |table_name, rows|
          existing = fetch_rows(table_name, rows.map { |r| r["key"] })
          rows.each do |row|
            current = existing.find { |db_row| key_match?(table_name, db_row, row["key"]) }
            state[row["id"]] =
              if current.nil?
                nil
              else
                row["values"].keys.select { |column| current[column].nil? && !row["values"][column].nil? }
              end
          end
        end
        state
      end

      def expected_boundaries
        boundaries = [empty_boundary]
        stashed = Hash.new { |h, k| h[k] = nil }
        source_values = @manifest.rows.each_with_object({}) { |row, memo| memo[row["id"]] = row["values"] }

        @manifest.transactions.each do |tx|
          tx["ops"].each do |op|
            case op["kind"]
            when "insert"
              stashed[op["row_id"]] = (op["stash_columns"] || []).reject { |column| source_values[op["row_id"]][column].nil? }
            when "update"
              stashed[op["row_id"]] = []
            end
          end

          boundary = {}
          @manifest.rows.each { |row| boundary[row["id"]] = stashed[row["id"]].nil? ? nil : stashed[row["id"]].dup }
          boundaries << boundary
        end
        boundaries
      end

      def empty_boundary
        @manifest.rows.each_with_object({}) { |row, memo| memo[row["id"]] = nil }
      end

      def states_equal?(expected, actual)
        expected.all? do |row_id, stash|
          if stash.nil?
            actual[row_id].nil?
          else
            actual[row_id] == stash
          end
        end
      end

      def mismatch_message(actual, boundaries)
        offenders = @manifest.rows.reject do |row|
          boundaries.any? { |boundary| boundary[row["id"]] == actual[row["id"]] }
        end
        labels = offenders.map { |row| "#{row["table"]}(#{row["key"].inspect})" }
        labels = @manifest.rows.map { |row| "#{row["table"]}(#{row["key"].inspect})" } if labels.empty?
        "Destination state matches no planned transaction boundary. " \
          "Stopping to protect committed data. Offending rows: #{labels.join(", ")}"
      end

      def fetch_rows(table_name, keys)
        table = @tables.fetch(table_name)
        columns = @columns.fetch(table_name)
        return [] if keys.empty?

        params = []
        tuples = keys.map do |key|
          placeholders = @primary_keys.fetch(table_name).map do |column|
            params << key[column]
            "$#{params.size}"
          end
          "(#{placeholders.join(", ")})"
        end
        pk_list = @primary_keys.fetch(table_name).map { |c| quote_ident(c) }.join(", ")
        column_list = columns.map { |c| quote_ident(c) }.join(", ")
        @destination.execute(
          "SELECT #{column_list} FROM #{quote_ident_full(table)} WHERE (#{pk_list}) IN (#{tuples.join(", ")})",
          params
        )
      end

      def key_match?(table_name, db_row, key)
        @primary_keys.fetch(table_name).all? { |column| db_row[column].to_s == key[column].to_s }
      end

      def rows_by_table
        @manifest.rows.group_by { |row| row["table"] }
      end

      def manifest_row(row_id)
        @manifest.rows.find { |row| row["id"] == row_id } ||
          raise(PgSync::Error, "Manifest is missing row #{row_id}")
      end
    end
  end
end
