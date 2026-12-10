# frozen_string_literal: true

module Ridgepole
  module Handover
    # Serializes catalog snapshots and indexes to stable JSON. Loading a
    # snapshot rebuilds exactly the same fact object a live read would.
    module Snapshot
      module_function

      def dump(catalog)
        JSON.pretty_generate(catalog.fact) + "\n"
      end

      def write(path, catalog)
        FileUtils.mkdir_p(File.dirname(path))
        File.write(path, dump(catalog))
        path
      end

      def load(path)
        raise Error, "snapshot not found: #{path}" unless File.file?(path)

        parse(JSON.parse(File.read(path)), source: path)
      end

      def parse(data, source: 'inline')
        raise Error, 'snapshot must be a JSON object' unless data.is_a?(Hash)

        relations = {}
        (data['relations'] || []).each do |row|
          relation = Catalog::Relation.new(oid: row['oid'], schema: row['schema'], name: row['name'],
                                           kind: row['kind'].to_s, valid: row['valid'] != false)
          relations[relation.name] = relation
        end

        indices = {}
        (data['indices'] || []).each do |row|
          index = Catalog::Index.new(oid: row['oid'], schema: row['schema'], table: row['table'],
                                     name: row['name'], columns: Array(row['columns']).map(&:to_s),
                                     unique: row['unique'] ? true : false,
                                     valid: row['valid'] == true, definition: row['definition'])
          indices[index.table] ||= {}
          indices[index.table][index.name] = index
        end

        constraints = {}
        (data['constraints'] || []).each do |row|
          constraint = Catalog::Constraint.new(oid: row['oid'], schema: row['schema'],
                                               table: row['table'], name: row['name'],
                                               type: row['type'].to_s,
                                               validated: row['valid'] == true,
                                               definition: row['definition'])
          constraints[constraint.table] ||= {}
          constraints[constraint.table][constraint.name] = constraint
        end

        foreign_keys = (data['foreign_keys'] || []).map do |row|
          Catalog::ForeignKey.new(oid: row['oid'], schema: row['schema'], table: row['table'],
                                  name: row['name'], to_table: row['to_table'],
                                  columns: Array(row['columns']).map(&:to_s),
                                  ref_columns: Array(row['ref_columns']).map(&:to_s),
                                  validated: row['valid'] == true, definition: row['definition'])
        end

        clients = {}
        (data['clients'] || []).each do |row|
          client = Catalog::Client.new(name: row['name'], schema: row['schema'],
                                       state: row['state'].to_s, last_write: row['last_write'],
                                       last_seen: parse_time(row['last_seen']))
          clients[client.name] = client
        end

        relation_checks = {}
        (data['relation_checks'] || []).each do |row|
          check = Catalog::RelationCheck.new(
            table: row['table'], parent: row['parent'],
            child_columns: Array(row['child_columns']).map(&:to_s),
            parent_columns: Array(row['parent_columns']).map(&:to_s),
            orphans: row['orphans'], checked_at: parse_time(row['checked_at']),
            source: row['source']
          )
          relation_checks[[check.table, check.parent.to_s]] = check
        end

        Catalog.new(
          relations: relations, indices: indices, constraints: constraints,
          foreign_keys: foreign_keys, clients: clients, relation_checks: relation_checks,
          database: data['database'], captured_at: parse_time(data['captured_at']),
          source: data['source'] || source, snapshot_id: data['snapshot_id']
        )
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
