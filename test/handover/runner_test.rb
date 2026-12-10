# frozen_string_literal: true

require_relative 'helper'
require 'tmpdir'

class RunnerTest < Minitest::Test
  include HandoverFixture

  def with_runner
    Dir.mktmpdir do |dir|
      ledger = Ridgepole::Handover::Ledger.new(File.join(dir, 'ledger.jsonl'))
      yield Ridgepole::Handover::Runner.new(manifest, ledger: ledger), ledger
    end
  end

  def test_night_without_window_keeps_state
    with_runner do |runner, ledger|
      entry = runner.night('2026-12-08', catalog: catalog(baseline), dry_run: true)

      assert_equal 'no_window', entry['status']
      assert_empty entry['writes']
      assert_equal 'no approved window is registered for 2026-12-08', entry['note']
      assert_equal 1, ledger.records.size
    end
  end

  def test_conflict_makes_no_writes
    data = baseline
    data['indices'] = [
      index_entry(table: 'inventory_items', name: 'idx_inventory_items_catalogue_ref', valid: true),
      index_entry(table: 'stock_notes', name: 'idx_stock_notes_catalogue_ref', valid: true),
    ]
    data['foreign_keys'] = [
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: false),
      foreign_key_entry(table: 'stock_notes', name: 'stock_notes_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: false),
    ]
    data['relation_checks'] = [
      relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2'),
      relation_check_entry(table: 'stock_notes', parent: 'catalogue_refs_v2'),
    ]

    with_runner do |runner, ledger|
      entry = runner.night('2026-12-14', catalog: catalog(data), dry_run: true)

      assert_equal 'conflict', entry['status']
      assert_empty entry['writes']
      assert_match(/share 1 verification slot/, entry['conflict']['message'])
      assert_equal ledger.records.size, 1
      assert_equal entry['before']['catalog_digest'], entry['after']['catalog_digest']
    end
  end

  def test_accepted_night_records_before_and_after
    data = baseline
    data['indices'] = [index_entry(table: 'stock_notes', name: 'idx_stock_notes_catalogue_ref', valid: true)]
    data['relation_checks'] = [relation_check_entry(table: 'stock_notes', parent: 'catalogue_refs_v2')]

    with_runner do |runner, ledger|
      entry = runner.night('2026-12-07', catalog: catalog(data), dry_run: true)

      assert_equal 'rehearsed', entry['status']
      assert(entry['writes'].any?)
      refute_equal entry['before']['catalog_digest'], entry['after']['catalog_digest']
      record = ledger.records.last
      assert_equal 'rehearsed', record['status']
      assert_equal entry['before']['catalog_digest'], record['before']['catalog_digest']
    end
  end

  def test_resume_after_partial_night_uses_catalog_not_history
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref__handover_staging', valid: true)]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]

    with_runner do |runner, _ledger|
      first = runner.night('2026-12-14', catalog: catalog(data), dry_run: true)
      after_first = runner.final_catalog

      # Simulate a crash after the rename: the final index exists but nothing
      # else advanced.
      resumed = Ridgepole::Handover::Snapshot.parse(
        JSON.parse(JSON.generate(after_first.fact)).tap do |fact|
          fact['foreign_keys'] = baseline['foreign_keys']
        end
      )
      second = runner.night('2026-12-14', catalog: resumed, dry_run: true)
      kinds = second['writes'].map { |write| write['kind'] }

      assert_includes kinds, 'add_foreign_key'
      refute_includes kinds, 'rename_index'
      resumed_item = second['after']['tables'].find { |t| t['table'] == 'inventory_items' }
      assert_equal 'valid_final', resumed_item['index']['state']
      assert_equal 'done', resumed_item['verify']['state']
    end
  end

  def test_retirement_refused_while_clients_remain
    data = baseline
    data['indices'] = [
      index_entry(table: 'inventory_items', name: 'idx_inventory_items_catalogue_ref', valid: true),
      index_entry(table: 'stock_notes', name: 'idx_stock_notes_catalogue_ref', valid: true),
    ]
    data['foreign_keys'] = [
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: true),
      foreign_key_entry(table: 'stock_notes', name: 'stock_notes_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: true),
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v1_fk',
                        to_table: 'catalogue_refs_v1'),
      foreign_key_entry(table: 'stock_notes', name: 'stock_notes_catalogue_refs_v1_fk',
                        to_table: 'catalogue_refs_v1'),
    ]
    data['relation_checks'] = [
      relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2'),
      relation_check_entry(table: 'stock_notes', parent: 'catalogue_refs_v2'),
    ]
    data['clients'] = [client_entry(name: 'terminal-01', last_write: 'catalogue_refs_v1')]

    with_runner do |runner, _ledger|
      entry = runner.night('2026-12-21', catalog: catalog(data), dry_run: true)
      retire = entry['after']['tables'].first['retire']

      assert_equal 'blocked_clients', retire['state']
      assert_equal 'idle', entry['status']
      refute(runner.final_catalog.relation_retired?('catalogue_refs_v1'))
    end
  end
end
