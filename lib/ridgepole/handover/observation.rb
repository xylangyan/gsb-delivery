# frozen_string_literal: true

module Ridgepole
  module Handover
    # Builds the catalog observed at the start of a night.
    #
    # Live mode reads pg catalogs and runs the declared row-level relation
    # checks against the real tables. Offline mode trusts the supplied
    # snapshot, including any relation checks it already carries, so a replay
    # cannot invent evidence that was never observed.
    class Observation
      def initialize(manifest, connection: nil, clock: nil, snapshot: nil)
        @manifest = manifest
        @connection = connection
        @clock = clock || Time.now
        @snapshot = snapshot
      end

      def live?
        !@connection.nil?
      end

      def capture
        return offline unless live?

        reader = CatalogReader.new(@connection, client_table:, clock: @clock)
        catalog = reader.read
        checks = @manifest.tables.values.to_h do |table|
          check = reader.read_relation_check(table, table.new_parent)
          [[table.child_table, table.new_parent], check]
        end
        rebuild_checks(catalog, checks)
      end

      def offline
        raise Error, 'offline observation requires a snapshot' unless @snapshot

        @snapshot
      end

      private

      def client_table
        config = @manifest.data['clients']
        return nil unless config.is_a?(Hash) && config['schema'] && config['name']

        { schema: config['schema'], name: config['name'] }
      end

      def rebuild_checks(catalog, checks)
        Catalog.new(
          relations: catalog.relations,
          indices: catalog.indices,
          constraints: catalog.constraints,
          foreign_keys: catalog.foreign_keys,
          clients: catalog.clients,
          relation_checks: checks,
          database: catalog.database,
          captured_at: catalog.captured_at,
          source: catalog.source,
          snapshot_id: catalog.snapshot_id
        )
      end
    end
  end
end
