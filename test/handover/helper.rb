# frozen_string_literal: true

$LOAD_PATH << File.expand_path('../../lib', __dir__)

require 'minitest/autorun'
require 'json'
require 'ridgepole/handover'

module HandoverFixture
  ROOT = File.expand_path('../..', __dir__)
  MANIFEST = File.join(ROOT, 'examples/handover/sorting/manifest.yml')

  def manifest
    @manifest ||= Ridgepole::Handover::Manifest.load(MANIFEST)
  end

  def relation(name, kind: 'table', valid: true)
    { 'oid' => "oid-#{name}", 'schema' => 'public', 'name' => name, 'kind' => kind, 'valid' => valid }
  end

  def index_entry(table:, name:, valid: true, columns: ['catalogue_ref'])
    { 'oid' => "oid-#{name}", 'schema' => 'public', 'table' => table, 'name' => name,
      'columns' => columns, 'unique' => false, 'valid' => valid, 'definition' => "INDEX #{name}" }
  end

  def foreign_key_entry(table:, name:, to_table:, valid: true, columns: ['catalogue_ref'],
                        ref_columns: ['id'])
    { 'oid' => "oid-#{name}", 'schema' => 'public', 'table' => table, 'name' => name,
      'to_table' => to_table, 'columns' => columns, 'ref_columns' => ref_columns,
      'valid' => valid, 'definition' => "FK #{name}" }
  end

  def client_entry(name:, last_write: nil, state: 'active')
    { 'name' => name, 'schema' => 'public', 'state' => state, 'last_write' => last_write }
  end

  def relation_check_entry(table:, parent:, orphans: 0, source: 'fixture')
    columns = manifest.table(table).relation_check['child_columns']
    ref_columns = manifest.table(table).relation_check['parent_columns']
    { 'table' => table, 'parent' => parent, 'child_columns' => columns,
      'parent_columns' => ref_columns, 'orphans' => orphans,
      'checked_at' => '2026-12-07T00:00:00Z', 'source' => source }
  end

  # Baseline: both parents exist, both children exist, and both children still
  # reference the old parent. Indexes have not been built yet.
  def baseline
    {
      'database' => 'sorting_library',
      'captured_at' => '2026-12-07T00:00:00Z',
      'source' => 'fixture',
      'relations' => [
        relation('catalogue_refs_v1'),
        relation('catalogue_refs_v2'),
        relation('inventory_items'),
        relation('stock_notes'),
      ],
      'indices' => [],
      'constraints' => [],
      'foreign_keys' => [
        foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v1_fk',
                          to_table: 'catalogue_refs_v1'),
        foreign_key_entry(table: 'stock_notes', name: 'stock_notes_catalogue_refs_v1_fk',
                          to_table: 'catalogue_refs_v1'),
      ],
      'clients' => [
        client_entry(name: 'terminal-01', last_write: 'catalogue_refs_v1'),
        client_entry(name: 'terminal-02', last_write: 'catalogue_refs_v1'),
      ],
      'relation_checks' => [],
    }
  end

  def catalog(data)
    Ridgepole::Handover::Snapshot.parse(data)
  end
end
