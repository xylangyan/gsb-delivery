# frozen_string_literal: true

require_relative 'helper'

class PlannerTest < Minitest::Test
  include HandoverFixture

  def planner_for(data)
    Ridgepole::Handover::Planner.new(manifest, catalog(data))
  end

  def test_invalid_final_index_is_not_proof
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref', valid: false)]
    plan = planner_for(data).table_plan(manifest.table('inventory_items'))

    assert_equal 'invalid_final', plan['index']['state']
    assert_equal false, plan['verify']['ready']
    assert_equal 'index_not_ready', plan['verify']['state']
  end

  def test_valid_staging_index_is_not_final_name
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref__handover_staging', valid: true)]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]
    plan = planner_for(data).table_plan(manifest.table('inventory_items'))

    assert_equal 'valid_staging', plan['index']['state']
    assert_equal false, plan['index']['final_named']
    assert_equal 'index_not_ready', plan['verify']['state']
  end

  def test_index_actions_rename_staging_then_verify
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref__handover_staging', valid: true)]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]
    planner = planner_for(data)
    window = manifest.window_for('2026-12-14')
    actions = planner.actions_for(window, window.night,
                                  { 'accepted' => [{ 'table' => 'inventory_items' }], 'rejected' => [] })
    kinds = actions.select { |action| action.table == 'inventory_items' }.map(&:kind)

    assert_equal %i[rename_index add_foreign_key validate_foreign_key], kinds
  end

  def test_unvalidated_foreign_key_only_needs_validation
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref', valid: true)]
    data['foreign_keys'] = [
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: false),
    ]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]
    planner = planner_for(data)
    window = manifest.window_for('2026-12-14')
    actions = planner.actions_for(window, window.night,
                                  { 'accepted' => [{ 'table' => 'inventory_items' }], 'rejected' => [] })

    accepted_actions = actions.select { |action| action.table == 'inventory_items' }
    assert_equal %i[validate_foreign_key], accepted_actions.map(&:kind)
  end

  def test_row_level_mismatch_blocks_validation
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref', valid: true)]
    data['foreign_keys'] = [
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: false),
    ]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2', orphans: 4)]
    plan = planner_for(data).table_plan(manifest.table('inventory_items'))

    assert_equal 'relation_mismatch', plan['verify']['state']
    assert_equal false, plan['verify']['ready']
  end

  def test_final_night_conflict_for_two_tables
    data = baseline
    %w[inventory_items stock_notes].each do |child|
      data['indices'] << index_entry(table: child, name: "idx_#{child}_catalogue_ref", valid: true)
    end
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

    planner = planner_for(data)
    window = manifest.window_for('2026-12-14')
    decision = planner.window_decision(window, window.night)

    assert_equal 'conflict', decision['outcome']
    assert_empty decision['accepted']
    assert_equal %w[inventory_items stock_notes], decision['conflict']['tables'].sort
    assert_equal 1, decision['conflict']['capacity']
    assert_match(/share 1 verification slot/, decision['conflict']['message'])
  end

  def test_note_table_may_verify_early_when_relation_proven
    data = baseline
    data['indices'] = [index_entry(table: 'stock_notes', name: 'idx_stock_notes_catalogue_ref', valid: true)]
    data['foreign_keys'] = [
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v1_fk',
                        to_table: 'catalogue_refs_v1'),
      foreign_key_entry(table: 'stock_notes', name: 'stock_notes_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: false),
    ]
    data['relation_checks'] = [relation_check_entry(table: 'stock_notes', parent: 'catalogue_refs_v2')]

    planner = planner_for(data)
    early = manifest.window_for('2026-12-07')
    decision = planner.window_decision(early, early.night)

    assert_equal 'accepted', decision['outcome']
    assert_equal ['stock_notes'], decision['accepted'].map { |candidate| candidate['table'] }
  end

  def test_inventory_never_eligible_before_final_night
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items', name: 'idx_inventory_items_catalogue_ref', valid: true)]
    data['foreign_keys'] = [
      foreign_key_entry(table: 'inventory_items', name: 'inventory_items_catalogue_refs_v2_fk',
                        to_table: 'catalogue_refs_v2', valid: false),
      foreign_key_entry(table: 'stock_notes', name: 'stock_notes_catalogue_refs_v1_fk',
                        to_table: 'catalogue_refs_v1'),
    ]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]

    planner = planner_for(data)
    early = manifest.window_for('2026-12-07')
    decision = planner.window_decision(early, early.night)

    assert_equal 'idle', decision['outcome']
  end

  def test_retirement_stays_blocked_while_clients_write_old_parent
    plan = planner_for(baseline).table_plan(manifest.table('inventory_items'))
    assert_equal 'blocked_clients', plan['retire']['state']
    assert_equal %w[terminal-01 terminal-02],
                 plan['retire']['clients_writing_old_parent'].map { |client| client['name'] }
  end

  def test_retirement_becomes_pending_once_clients_leave
    data = baseline
    data['clients'] = [client_entry(name: 'terminal-01', last_write: 'catalogue_refs_v2')]
    plan = planner_for(data).table_plan(manifest.table('inventory_items'))
    assert_equal 'pending', plan['retire']['state']
  end

  def test_retirement_not_before_is_enforced
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items', name: 'idx_inventory_items_catalogue_ref', valid: true)]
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
    data['clients'] = []
    planner = planner_for(data)
    early = manifest.window_for('2026-12-14')

    assert_empty planner.retire_actions(early, early.night)
    late = manifest.window_for('2026-12-21')
    actions = planner.retire_actions(late, late.night)
    assert(actions.any?)
  end
end
