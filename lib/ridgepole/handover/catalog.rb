# frozen_string_literal: true

module Ridgepole
  module Handover
    # Physical catalog facts plus the data-level relation checks. All facts are
    # plain values so the same object can be produced by a live read, loaded
    # from an offline snapshot, or rebuilt by the replay engine.
    class Catalog
      Relation = Struct.new(:oid, :schema, :name, :kind, :valid, keyword_init: true) do
        def valid?
          valid != false && kind.to_s != 'retired'
        end

        def retired?
          kind.to_s == 'retired'
        end

        def identity
          { 'object' => 'relation', 'oid' => oid, 'schema' => schema, 'name' => name,
            'kind' => kind.to_s, 'valid' => valid? }
        end
      end

      Index = Struct.new(:oid, :schema, :table, :name, :columns, :unique, :valid,
                         :definition, keyword_init: true) do
        def valid?
          valid == true
        end

        def identity
          { 'object' => 'index', 'oid' => oid, 'schema' => schema, 'table' => table,
            'name' => name, 'valid' => valid? }
        end
      end

      Constraint = Struct.new(:oid, :schema, :table, :name, :type, :validated,
                              :definition, keyword_init: true) do
        def valid?
          validated == true
        end

        def identity
          { 'object' => 'constraint', 'oid' => oid, 'schema' => schema, 'table' => table,
            'name' => name, 'type' => type.to_s, 'valid' => valid? }
        end
      end

      ForeignKey = Struct.new(:oid, :schema, :table, :name, :to_table, :columns,
                              :ref_columns, :validated, :definition, keyword_init: true) do
        def valid?
          validated == true
        end

        def identity
          { 'object' => 'foreign_key', 'oid' => oid, 'schema' => schema, 'table' => table,
            'name' => name, 'to_table' => to_table, 'valid' => valid? }
        end
      end

      Client = Struct.new(:name, :schema, :state, :last_write, :last_seen,
                          keyword_init: true) do
        def revoked?
          %w[retired revoked removed].include?(state.to_s)
        end

        def identity
          { 'object' => 'client', 'name' => name, 'schema' => schema, 'state' => state.to_s,
            'last_write' => last_write }
        end
      end

      RelationCheck = Struct.new(:table, :parent, :child_columns, :parent_columns,
                                 :orphans, :checked_at, :source, keyword_init: true) do
        def ok?
          orphans.is_a?(Integer) && orphans.zero?
        end

        def identity
          { 'object' => 'relation_check', 'table' => table, 'parent' => parent,
            'orphans' => orphans, 'source' => source }
        end
      end

      attr_reader :relations, :indices, :constraints, :foreign_keys, :clients,
                  :relation_checks, :database, :captured_at, :source, :snapshot_id

      def self.empty(database: nil, captured_at: nil)
        new(database: database, captured_at: captured_at)
      end

      def initialize(relations: {}, indices: {}, constraints: {}, foreign_keys: [], clients: {},
                     relation_checks: {}, database: nil, captured_at: nil, source: 'none',
                     snapshot_id: nil)
        @relations = relations
        @indices = indices
        @constraints = constraints
        @foreign_keys = foreign_keys
        @clients = clients
        @relation_checks = relation_checks
        @database = database
        @captured_at = captured_at
        @source = source
        @snapshot_id = snapshot_id
      end

      def relation(name)
        @relations[name.to_s]
      end

      def relation_exists?(name)
        !relation(name).nil?
      end

      def relation_valid?(name)
        found = relation(name)
        found && found.valid? ? true : false
      end

      def relation_retired?(name)
        (found = relation(name)) && found.retired? ? true : false
      end

      def index(table, name)
        @indices.fetch(table.to_s, {})[name.to_s]
      end

      def index_exists?(table, name)
        !index(table, name).nil?
      end

      def index_valid?(table, name)
        found = index(table, name)
        found && found.valid? ? true : false
      end

      def index_of_table(table)
        @indices.fetch(table.to_s, {}).values
      end

      def constraint(table, name)
        @constraints.fetch(table.to_s, {})[name.to_s]
      end

      def constraint_exists?(table, name)
        !constraint(table, name).nil?
      end

      def constraints_of_table(table)
        @constraints.fetch(table.to_s, {}).values
      end

      def foreign_keys_for(table)
        @foreign_keys.select { |foreign_key| foreign_key.table.to_s == table.to_s }
      end

      def foreign_key(table, name)
        foreign_keys_for(table).find { |foreign_key| foreign_key.name.to_s == name.to_s }
      end

      def foreign_keys_to(table, parent)
        foreign_keys_for(table).select { |foreign_key| foreign_key.to_table.to_s == parent.to_s }
      end

      def any_foreign_key_to?(table, parent)
        !foreign_keys_to(table, parent).empty?
      end

      def foreign_keys_pointing_to(parent)
        @foreign_keys.select { |foreign_key| foreign_key.to_table.to_s == parent.to_s }
      end

      def client(name)
        @clients[name.to_s]
      end

      def known_client?(name)
        @clients.key?(name.to_s)
      end

      def clients_writing(parent)
        @clients.values.select do |client|
          !client.revoked? && client.last_write.to_s == parent.to_s
        end.sort_by(&:name)
      end

      def relation_check(table, parent)
        @relation_checks.fetch([table.to_s, parent.to_s]) do
          @relation_checks[table.to_s]
        end
      end

      def relation_verified?(table, parent)
        check = relation_check(table, parent)
        check && check.ok? ? true : false
      end

      def fact
        {
          'database' => database,
          'captured_at' => captured_at && captured_at.utc.iso8601,
          'source' => source,
          'snapshot_id' => snapshot_id,
          'relations' => @relations.values.map { |relation| serialize_relation(relation) }.sort_by { |row| [row['schema'], row['name']] },
          'indices' => index_rows,
          'constraints' => constraint_rows,
          'foreign_keys' => @foreign_keys.map { |foreign_key| serialize_foreign_key(foreign_key) }.sort_by { |row| [row['schema'], row['table'], row['name']] },
          'clients' => @clients.values.map { |client| serialize_client(client) }.sort_by { |row| row['name'] },
          'relation_checks' => relation_check_rows,
        }
      end

      def digest
        Canonical.digest(fact)
      end

      # Independent copy used to record the "before" facts without letting the
      # executor's in-place simulation mutate them.
      def deep_copy
        Snapshot.parse(JSON.parse(JSON.generate(fact)))
      end

      def deep_copy
        Snapshot.parse(JSON.parse(JSON.generate(fact)))
      end

      private

      def index_rows
        @indices.values.flat_map do |per_table|
          per_table.values.map { |index| serialize_index(index) }
        end.sort_by { |row| [row['schema'], row['table'], row['name']] }
      end

      def constraint_rows
        @constraints.values.flat_map do |per_table|
          per_table.values.map { |constraint| serialize_constraint(constraint) }
        end.sort_by { |row| [row['schema'], row['table'], row['name']] }
      end

      def relation_check_rows
        @relation_checks.values.map do |check|
          {
            'table' => check.table,
            'parent' => check.parent,
            'child_columns' => check.child_columns.to_a.map(&:to_s),
            'parent_columns' => check.parent_columns.to_a.map(&:to_s),
            'orphans' => check.orphans,
            'checked_at' => check.checked_at && check.checked_at.utc.iso8601,
            'source' => check.source,
          }
        end.sort_by { |row| [row['table'], row['parent'].to_s] }
      end

      def serialize_relation(relation)
        { 'oid' => relation.oid, 'schema' => relation.schema, 'name' => relation.name,
          'kind' => relation.kind.to_s, 'valid' => relation.valid? }
      end

      def serialize_index(index)
        { 'oid' => index.oid, 'schema' => index.schema, 'table' => index.table,
          'name' => index.name, 'columns' => index.columns.to_a.map(&:to_s),
          'unique' => index.unique ? true : false, 'valid' => index.valid?,
          'definition' => index.definition }
      end

      def serialize_constraint(constraint)
        { 'oid' => constraint.oid, 'schema' => constraint.schema, 'table' => constraint.table,
          'name' => constraint.name, 'type' => constraint.type.to_s,
          'valid' => constraint.valid?, 'definition' => constraint.definition }
      end

      def serialize_foreign_key(foreign_key)
        { 'oid' => foreign_key.oid, 'schema' => foreign_key.schema, 'table' => foreign_key.table,
          'name' => foreign_key.name, 'to_table' => foreign_key.to_table,
          'columns' => foreign_key.columns.to_a.map(&:to_s),
          'ref_columns' => foreign_key.ref_columns.to_a.map(&:to_s),
          'valid' => foreign_key.valid?, 'definition' => foreign_key.definition }
      end

      def serialize_client(client)
        { 'name' => client.name, 'schema' => client.schema, 'state' => client.state.to_s,
          'last_write' => client.last_write,
          'last_seen' => client.last_seen && client.last_seen.utc.iso8601 }
      end
    end
  end
end
