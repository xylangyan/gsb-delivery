# frozen_string_literal: true

module Ridgepole
  module Handover
    # Applies planner actions. In live mode statements run through
    # ActiveRecord and the catalog is re-read afterwards; in rehearsal mode
    # effects are applied to an in-memory catalog so a night replays offline.
    #
    # Actions are idempotent by construction: each is a function of the catalog
    # observed this night, and before executing one the executor re-checks that
    # its effect is still missing.
    class Executor
      attr_reader :manifest, :connection, :catalog, :result

      def initialize(manifest, connection: nil, catalog: nil, dry_run: false)
        @manifest = manifest
        @connection = connection
        @catalog = catalog
        @dry_run = dry_run
        @result = { 'applied' => [], 'rehearsed' => [], 'skipped' => [], 'errors' => [] }
      end

      def live?
        !@connection.nil? && !@dry_run
      end

      def run(actions)
        actions.each do |action|
          if already_done?(action)
            @result['skipped'] << describe(action, 'already_done')
            next
          end

          if live?
            run_live(action)
            break unless @result['errors'].empty?
          else
            run_rehearsal(action)
          end
        end

        @result
      end

      def final_catalog
        @catalog
      end

      def already_done?(action)
        table = manifest_table(action)

        case action.kind
        when :create_index_concurrently
          staging = @catalog.index(table.index['table'], SQL.staging_index_name(table))
          final = @catalog.index(table.index['table'], table.index['name'])
          staging&.valid? || final&.valid? ? true : false
        when :rename_index
          to = @catalog.index(table.index['table'], action.params['to'])
          !to.nil? && to.valid?
        when :drop_index
          !@catalog.index_exists?(table.index['table'], action.object_name)
        when :add_foreign_key
          fk = @catalog.foreign_key(action.table, action.object_name)
          !fk.nil? && fk.to_table.to_s == action.params['parent'].to_s
        when :validate_foreign_key
          fk = @catalog.foreign_key(action.table, action.object_name)
          !fk.nil? && fk.valid?
        when :drop_foreign_key
          @catalog.foreign_key(action.table, action.object_name).nil?
        when :retire_parent
          !@catalog.relation_exists?(action.object_name) || @catalog.relation_retired?(action.object_name)
        else
          false
        end
      end

      private

      def manifest_table(action)
        @manifest.table(action.table)
      end

      def run_live(action)
        @connection.transaction do
          Array(action.sql).each { |statement| @connection.execute(statement) }
        end
        @result['applied'] << describe(action, 'applied')
        @catalog = CatalogReader.new(@connection).read
      rescue StandardError => error
        @result['errors'] << describe(action, 'error', error.message)
      end

      def run_rehearsal(action)
        updated = Simulation.apply(action, @catalog, @manifest)
        if updated
          @catalog = updated
          @result['rehearsed'] << describe(action, 'rehearsed')
        else
          @result['skipped'] << describe(action, 'simulation_unsupported')
        end
      end

      def describe(action, status, detail = nil)
        {
          'id' => action.id,
          'kind' => action.kind.to_s,
          'table' => action.table,
          'object' => action.object_name,
          'authorization' => action.authorization,
          'status' => status,
          'detail' => detail,
          'sql' => Array(action.sql),
        }.compact
      end
    end

    # Applies action effects to a catalog fact stream for offline rehearsal.
    module Simulation
      module_function

      def apply(action, catalog, manifest)
        case action.kind
        when :create_index_concurrently
          table = manifest.table(action.table)
          add_index(catalog, table.index['table'], SQL.staging_index_name(table),
                    table.index['columns'], table.index['unique'])
        when :rename_index
          rename_index(catalog, manifest.table(action.table).index['table'],
                       action.params['from'], action.params['to'])
        when :drop_index
          drop_index(catalog, manifest.table(action.table).index['table'], action.object_name)
        when :add_foreign_key
          add_foreign_key(catalog, action.table, action.object_name,
                          action.params['parent'], action.params['columns'], action.params['ref_columns'])
        when :validate_foreign_key
          validate_foreign_key(catalog, action.table, action.object_name)
        when :drop_foreign_key
          drop_foreign_key(catalog, action.table, action.object_name)
        when :retire_parent
          retire_relation(catalog, action.object_name)
        else
          nil
        end
      end

      def add_index(catalog, table, name, columns, unique)
        catalog.indices[table.to_s] ||= {}
        catalog.indices[table.to_s][name.to_s] = Catalog::Index.new(
          oid: "sim-#{name}", schema: schema_of(catalog, table), table: table.to_s,
          name: name.to_s, columns: columns.to_a.map(&:to_s), unique: unique ? true : false,
          valid: true, definition: "SIMULATED #{table}.#{name}"
        )
        catalog
      end

      def rename_index(catalog, table, from, to)
        entry = catalog.indices.fetch(table.to_s, {})[from.to_s]
        return nil unless entry

        catalog.indices[table.to_s].delete(from.to_s)
        renamed = Catalog::Index.new(**entry.to_h.merge(name: to.to_s))
        catalog.indices[table.to_s][to.to_s] = renamed
        catalog
      end

      def drop_index(catalog, table, name)
        catalog.indices.fetch(table.to_s, {}).delete(name.to_s)
        catalog
      end

      def add_foreign_key(catalog, table, name, parent, columns, ref_columns)
        catalog.foreign_keys.reject! { |fk| fk.table.to_s == table.to_s && fk.name.to_s == name.to_s }
        catalog.foreign_keys << Catalog::ForeignKey.new(
          oid: "sim-#{name}", schema: schema_of(catalog, table), table: table.to_s,
          name: name.to_s, to_table: parent.to_s, columns: columns.to_a.map(&:to_s),
          ref_columns: ref_columns.to_a.map(&:to_s), validated: false,
          definition: "SIMULATED FK #{name}"
        )
        catalog
      end

      def validate_foreign_key(catalog, table, name)
        found = catalog.foreign_keys.find { |fk| fk.table.to_s == table.to_s && fk.name.to_s == name.to_s }
        found.validated = true if found
        catalog
      end

      def drop_foreign_key(catalog, table, name)
        catalog.foreign_keys.reject! { |fk| fk.table.to_s == table.to_s && fk.name.to_s == name.to_s }
        catalog
      end

      def retire_relation(catalog, name)
        found = catalog.relations[name.to_s]
        if found
          found.kind = :retired
          found.valid = false
        else
          catalog.relations[name.to_s] = Catalog::Relation.new(
            oid: "sim-#{name}", schema: 'public', name: name.to_s, kind: :retired, valid: false
          )
        end
        catalog
      end

      def schema_of(catalog, table)
        catalog.relations[table.to_s]&.schema || 'public'
      end
    end
  end
end
