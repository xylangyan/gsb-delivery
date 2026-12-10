# frozen_string_literal: true

require_relative 'helper'

class ExecutorTest < Minitest::Test
  include HandoverFixture

  def planner_with(data)
    Ridgepole::Handover::Planner.new(manifest, catalog(data))
  end

  def test_rehearsal_applies_actions_without_repeating_them
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref__handover_staging', valid: true)]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]

    planner = planner_with(data)
    window = manifest.window_for('2026-12-14')
    actions = planner.actions_for(window, window.night,
                                  { 'accepted' => [{ 'table' => 'inventory_items' }], 'rejected' => [] })

    executor = Ridgepole::Handover::Executor.new(manifest, catalog: catalog(data))
    result = executor.run(actions)

    assert_equal 0, result['errors'].size
    assert(result['rehearsed'].any?)
    refute(executor.final_catalog.index_exists?('inventory_items', 'idx_inventory_items_catalogue_ref__handover_staging'))
    assert(executor.final_catalog.index_valid?('inventory_items', 'idx_inventory_items_catalogue_ref'))
    assert(executor.final_catalog.foreign_key('inventory_items', 'inventory_items_catalogue_refs_v2_fk')&.valid?)
  end

  def test_second_run_is_idempotent
    data = baseline
    data['indices'] = [index_entry(table: 'inventory_items',
                                   name: 'idx_inventory_items_catalogue_ref__handover_staging', valid: true)]
    data['relation_checks'] = [relation_check_entry(table: 'inventory_items', parent: 'catalogue_refs_v2')]
    planner = planner_with(data)
    window = manifest.window_for('2026-12-14')

    first = Ridgepole::Handover::Executor.new(manifest, catalog: catalog(data))
    first.run(planner.actions_for(window, window.night, { 'accepted' => [{ 'table' => 'inventory_items' }], 'rejected' => [] }))

    second = Ridgepole::Handover::Executor.new(manifest, catalog: first.final_catalog)
    result = second.run(planner.actions_for(window, window.night, { 'accepted' => [{ 'table' => 'inventory_items' }], 'rejected' => [] }))

    assert_equal 0, result['rehearsed'].size
    assert(result['skipped'].any?)
  end

  def test_retire_parent_marks_relation_retired
    action = Ridgepole::Handover::Action.new(
      id: 'inventory_items/retire_parent', kind: :retire_parent, table: 'inventory_items',
      object_name: 'catalogue_refs_v1', params: { 'parent' => 'catalogue_refs_v1' }, sql: []
    )
    executor = Ridgepole::Handover::Executor.new(manifest, catalog: catalog(baseline))
    executor.run([action])

    assert(executor.final_catalog.relation_retired?('catalogue_refs_v1'))
  end
end
