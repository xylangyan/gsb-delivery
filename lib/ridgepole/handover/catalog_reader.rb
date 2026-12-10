# frozen_string_literal: true

module Ridgepole
  module Handover
    # Reads live PostgreSQL catalogs into the same fact shape an offline
    # snapshot uses, so live and offline paths share every downstream decision.
    class CatalogReader
      def self.client_table(schema:, name:)
        { schema: schema, name: name }
      end

      def initialize(connection, client_table: nil, clock: nil)
        @connection = connection
        @client_table = client_table
        @clock = clock || Time.now
      end

      def read
        Catalog.new(
          relations: read_relations,
          indices: read_indices,
          constraints: read_constraints,
          foreign_keys: read_foreign_keys,
          clients: read_clients,
          relation_checks: {},
          database: current_database,
          captured_at: @clock,
          source: 'live',
          snapshot_id: nil
        )
      end

      def read_relation_check(table, parent)
        raise Error, 'relation checks require a live connection' unless @connection

        sql = SQL.relation_check(table, parent)
        orphans = @connection.select_value(sql).to_i
        Catalog::RelationCheck.new(
          table: table.child_table,
          parent: parent,
          child_columns: table.relation_check['child_columns'],
          parent_columns: table.relation_check['parent_columns'],
          orphans: orphans,
          checked_at: @clock,
          source: 'live'
        )
      end

      private

      def current_database
        @connection.select_value('SELECT current_database()')
      end

      def read_relations
        rows = @connection.select_all(<<~SQL)
          SELECT c.oid AS oid, n.nspname AS schema, c.relname AS name,
                 CASE c.relkind
                   WHEN 'r' THEN 'table'
                   WHEN 'p' THEN 'partitioned_table'
                   WHEN 'v' THEN 'view'
                   WHEN 'm' THEN 'materialized_view'
                   ELSE c.relkind::text
                 END AS kind,
                 (c.relkind IN ('r', 'p')) AS valid
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
            AND n.nspname !~ '^pg_toast'
            AND c.relkind IN ('r', 'p', 'v', 'm')
        SQL

        rows.each_with_object({}) do |row, relations|
          relation = Catalog::Relation.new(oid: row['oid'], schema: row['schema'], name: row['name'],
                                           kind: row['kind'].to_s, valid: row['valid'] != false)
          relations[relation.name] = relation
        end
      end

      def read_indices
        rows = @connection.select_all(<<~SQL)
          SELECT i.oid AS oid, n.nspname AS schema, t.relname AS table, i.relname AS name,
                 ix.indisunique AS is_unique, ix.indisvalid AS valid,
                 pg_get_indexdef(ix.indexrelid) AS definition,
                 ARRAY(
                   SELECT a.attname
                   FROM generate_subscripts(ix.indkey, 1) AS k
                   JOIN pg_attribute a ON a.attrelid = ix.indrelid AND a.attnum = ix.indkey[k]
                   ORDER BY k
                 ) AS columns
          FROM pg_index ix
          JOIN pg_class i ON i.oid = ix.indexrelid
          JOIN pg_class t ON t.oid = ix.indrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
          WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
        SQL

        rows.each_with_object({}) do |row, indices|
          index = Catalog::Index.new(oid: row['oid'], schema: row['schema'], table: row['table'],
                                     name: row['name'], columns: split_array(row['columns']),
                                     unique: truthy?(row['is_unique']), valid: truthy?(row['valid']),
                                     definition: row['definition'])
          indices[index.table] ||= {}
          indices[index.table][index.name] = index
        end
      end

      def read_constraints
        rows = @connection.select_all(<<~SQL)
          SELECT c.oid AS oid, n.nspname AS schema, t.relname AS table, c.conname AS name,
                 c.contype::text AS type, c.convalidated AS valid,
                 pg_get_constraintdef(c.oid) AS definition
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
          WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
        SQL

        rows.each_with_object({}) do |row, constraints|
          constraint = Catalog::Constraint.new(oid: row['oid'], schema: row['schema'],
                                               table: row['table'], name: row['name'],
                                               type: constraint_type(row['type']),
                                               validated: truthy?(row['valid']),
                                               definition: row['definition'])
          constraints[constraint.table] ||= {}
          constraints[constraint.table][constraint.name] = constraint
        end
      end

      def read_foreign_keys
        rows = @connection.select_all(<<~SQL)
          SELECT c.oid AS oid, n.nspname AS schema, t.relname AS table, c.conname AS name,
                 p.relname AS to_table, c.convalidated AS valid,
                 pg_get_constraintdef(c.oid) AS definition,
                 ARRAY(
                   SELECT a.attname
                   FROM generate_subscripts(c.conkey, 1) AS k
                   JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[k]
                   ORDER BY k
                 ) AS columns,
                 ARRAY(
                   SELECT a.attname
                   FROM generate_subscripts(c.confkey, 1) AS k
                   JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = c.confkey[k]
                   ORDER BY k
                 ) AS ref_columns
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
          JOIN pg_class p ON p.oid = c.confrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
          WHERE c.contype = 'f'
            AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        SQL

        rows.map do |row|
          Catalog::ForeignKey.new(
            oid: row['oid'], schema: row['schema'], table: row['table'], name: row['name'],
            to_table: row['to_table'], columns: split_array(row['columns']),
            ref_columns: split_array(row['ref_columns']), validated: truthy?(row['valid']),
            definition: row['definition']
          )
        end
      end

      def read_clients
        return {} unless @client_table

        schema = @client_table[:schema] || @client_table['schema']
        name = @client_table[:name] || @client_table['name']
        sql = "SELECT * FROM #{@connection.quote_table_name(schema)}.#{@connection.quote_table_name(name)}"

        @connection.select_all(sql).each_with_object({}) do |row, clients|
          client_name = row['name'] || row['client'] || row['client_name']
          client = Catalog::Client.new(name: client_name.to_s, schema: schema, state: row['state'].to_s,
                                       last_write: row['last_write'] || row['writes_parent'] || row['current_parent'],
                                       last_seen: parse_time(row['last_seen'] || row['last_write_at']))
          clients[client.name] = client
        end
      end

      def constraint_type(letter)
        { 'p' => :primary_key, 'u' => :unique, 'f' => :foreign_key,
          'c' => :check, 'x' => :exclusion }.fetch(letter, letter)
      end

      def split_array(value)
        return value if value.is_a?(Array)
        return [] if value.nil?

        value.to_s.split(',').map(&:strip)
      end

      def truthy?(value)
        %w[t true 1].include?(value.to_s.downcase)
      end

      def parse_time(value)
        return value if value.is_a?(Time)
        return nil if value.nil?

        Time.parse(value.to_s)
      rescue ArgumentError
        nil
      end
    end
  end
end
