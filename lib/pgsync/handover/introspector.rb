module PgSync
  module Handover
    # Builds a database-agnostic Model from the selected source rows and the
    # destination catalog. Rows already present in the destination are treated
    # as reusable reference objects, exactly like a normal pgsync run would.
    class Introspector
      include PgSync::Utils

      def initialize(source:, destination:, tasks:)
        @source = source
        @destination = destination
        @tasks = tasks
      end

      def build
        rows = []
        not_null = Hash.new { |h, k| h[k] = [] }
        hard_groups = Hash.new { |h, k| h[k] = [] }
        max_null = Hash.new { |h, k| h[k] = [] }
        primary_keys = {}

        destination_columns = load_columns(@destination)
        foreign_keys = load_foreign_keys
        check_constraints = load_checks
        selected = load_selected_rows

        @tasks.each do |task|
          table = task.table
          primary_keys[table.name] = task.to_primary_key
          columns = destination_columns[table] || []

          not_null[table.name] = columns.reject { |c| c[:nullable] }.map { |c| c[:name] }

          (check_constraints[table] || []).each do |definition|
            column_names = columns.map { |c| c[:name] }
            hard, max_checks = CheckParser.parse(definition, column_names)
            hard_groups[table.name].concat(hard)
            max_null[table.name].concat(max_checks)
          end
        end

        selected.each do |table, table_rows|
          fks = foreign_keys[table] || []
          table_rows.each do |values|
            key = key_for(table, values)
            edges = fks.map { |fk| build_edge(table, fk, values, selected) }
            rows << RowModel.new(
              id: row_id(table, key),
              table: table.name,
              key: key,
              values: values,
              edges: edges
            )
          end
        end

        preexisting = probe_preexisting(rows)
        mark_external_edges(rows, preexisting)

        Model.new(
          rows: rows,
          not_null: normalize(not_null),
          hard_groups: normalize(hard_groups),
          max_null_checks: normalize(max_null),
          primary_keys: primary_keys
        )
      end

      private

      def load_columns(data_source)
        query = <<~SQL
          SELECT table_schema AS schema, table_name AS table, column_name AS column,
                 is_nullable AS nullable
          FROM information_schema.columns
          WHERE is_generated = 'NEVER'
          ORDER BY 1, 2, 3
        SQL
        data_source.execute(query).group_by { |r| Table.new(r["schema"], r["table"]) }.map do |k, v|
          [k, v.map { |r| {name: r["column"], nullable: r["nullable"] == "YES"} }]
        end.to_h
      end

      def load_foreign_keys
        query = <<~SQL
          SELECT
            ns.nspname AS schema, rel.relname AS table, con.conname AS name,
            con.condeferrable AS deferrable, con.confmatchtype AS match_type,
            (
              SELECT array_agg(att.attname ORDER BY k.ord)
              FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
              JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = k.attnum
            ) AS columns,
            fns.nspname AS ref_schema, frel.relname AS ref_table,
            (
              SELECT array_agg(att.attname ORDER BY k.ord)
              FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
              JOIN pg_attribute att ON att.attrelid = con.confrelid AND att.attnum = k.attnum
            ) AS ref_columns
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace ns ON ns.oid = rel.relnamespace
          JOIN pg_class frel ON frel.oid = con.confrelid
          JOIN pg_namespace fns ON fns.oid = frel.relnamespace
          WHERE con.contype = 'f'
        SQL
        @destination.execute(query).group_by { |r| Table.new(r["schema"], r["table"]) }.map do |k, v|
          [k, v.map { |r| build_fk(r) }]
        end.to_h
      end

      def build_fk(row)
        FkRef.new(
          name: row["name"],
          columns: parse_pg_array(row["columns"]),
          ref_schema: row["ref_schema"],
          ref_table: row["ref_table"],
          ref_columns: parse_pg_array(row["ref_columns"]),
          match_full: row["match_type"] == "f",
          deferrable: row["deferrable"] == true || row["deferrable"] == "t"
        )
      end

      def load_checks
        query = <<~SQL
          SELECT ns.nspname AS schema, c.relname AS table,
                 pg_get_constraintdef(con.oid) AS definition
          FROM pg_constraint con
          JOIN pg_class c ON c.oid = con.conrelid
          JOIN pg_namespace ns ON ns.oid = c.relnamespace
          WHERE con.contype = 'c'
        SQL
        @destination.execute(query).group_by { |r| Table.new(r["schema"], r["table"]) }.map do |k, v|
          [k, v.map { |r| r["definition"] }]
        end.to_h
      end

      def load_selected_rows
        selected = {}
        @tasks.each do |task|
          raise PgSync::Error, "Primary key required for handover: #{task_name(task)}" if task.to_primary_key.empty?
          fields = task.shared_fields.map { |f| quote_ident(f) }.join(", ")
          clause = task.opts[:sql] ? " #{task.opts[:sql]}" : ""
          selected[task.table] = @source.execute("SELECT #{fields} FROM #{quote_ident_full(task.table)}#{clause}")
        end
        selected
      end

      def build_edge(table, fk, values, selected)
        fk_values = fk.columns.map { |column| values[column] }

        if fk_values.any?(&:nil?)
          # a partially or fully NULL source key is not enforced by the database
          return Edge.new(fk: fk, target_row_id: nil, external: true)
        end

        target = find_selected_target(fk, fk_values, selected)
        if target
          Edge.new(fk: fk, target_row_id: target, external: false)
        else
          # probe_preexisting confirms whether the destination really holds this parent
          Edge.new(fk: fk, target_row_id: nil, external: false)
        end
      end

      def find_selected_target(fk, fk_values, selected)
        target_table = selected.keys.find { |t| t.name == fk.ref_table && t.schema == fk.ref_schema } ||
          selected.keys.find { |t| t.name == fk.ref_table }
        return nil unless target_table

        wanted = fk.ref_columns.zip(fk_values).to_h
        selected[target_table].each do |row|
          return row_id(target_table, key_for(target_table, row)) if wanted.all? { |column, value| row[column] == value }
        end
        nil
      end

      # Batch-probe the destination for parents that no selected row supplies.
      def probe_preexisting(rows)
        found = Set.new
        grouped = {}

        rows.each do |row|
          row.edges.each do |edge|
            next if edge.external || !edge.target_row_id.nil?
            values = edge.fk.columns.map { |column| row.values[column] }
            next if values.any?(&:nil?)
            (grouped[edge.fk] ||= []) << [row, values]
          end
        end

        grouped.each do |fk, pairs|
          ref_table = @destination.tables.find { |t| t.name == fk.ref_table && t.schema == fk.ref_schema } ||
            @destination.tables.find { |t| t.name == fk.ref_table }
          next unless ref_table
          existing = existing_keys(ref_table, fk, pairs.map(&:last))
          pairs.each do |row, values|
            found << [row.id, fk.name, values] if existing.include?(values)
          end
        end
        found
      end

      def existing_keys(table, fk, value_lists)
        columns = fk.ref_columns.map { |c| quote_ident(c) }.join(", ")
        params = []
        tuples = value_lists.map do |values|
          placeholders = values.map { |v| params << v; "$#{params.size}" }.join(", ")
          "(#{placeholders})"
        end
        query = "SELECT #{columns} FROM #{quote_ident_full(table)} WHERE (#{columns}) IN (#{tuples.join(", ")})"
        @destination.execute(query, params).map { |r| fk.ref_columns.map { |c| r[c] } }
      end

      def mark_external_edges(rows, preexisting)
        rows.each do |row|
          row.edges.each do |edge|
            next if edge.external
            values = edge.fk.columns.map { |column| row.values[column] }
            edge.external = true if preexisting.include?([row.id, edge.fk.name, values])
          end
        end
      end

      def key_for(table, values)
        task = @tasks.find { |t| t.table == table }
        task.to_primary_key.each_with_object({}) { |column, memo| memo[column] = values[column] }
      end

      def row_id(table, key)
        "#{table.name}:#{stable_key(key)}"
      end

      def stable_key(key)
        key.map { |column, value| "#{column}=#{value.inspect}" }.join("|")
      end

      def parse_pg_array(value)
        return [] if value.nil?
        return value if value.is_a?(Array)
        value.delete_prefix("{").delete_suffix("}").split(",").map { |v| v.delete_prefix('"').delete_suffix('"') }
      end

      def normalize(hash)
        hash.default_proc = nil
        hash
      end
    end
  end
end
