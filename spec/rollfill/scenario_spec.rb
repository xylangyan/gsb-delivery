# frozen_string_literal: true

require_relative 'test_helper'
require_relative '../../lib/rollfill'
include Rollfill

module Rollfill
  # The exact scenario from the quality desk specification.
  module ScenarioBuild
    ORIGINAL = {1 => 8, 3 => 8, 5 => 4}.freeze

    def self.build_desk
      desk = Desk.new('col_x')
      ORIGINAL.each { |row, value| desk.add_observation(row, value) }
      desk.add_missing_range(0, 0)
      desk.add_missing_range(2, 2)
      desk.add_missing_range(4, 4)
      desk
    end

    def self.jia
      FillOrder.new(:jia, FillOrder::FORWARD, 0, 2)
    end

    def self.yi
      FillOrder.new(:yi, FillOrder::BACKWARD, 2, 4)
    end

    def self.bing
      FillOrder.new(:bing, FillOrder::BACKWARD, 3, 5)
    end
  end
end

RollfillTest.group('scenario: two on-time tickets') do |t|
  desk = Rollfill::ScenarioBuild.build_desk
  desk.approve(Rollfill::ScenarioBuild.jia)
  desk.approve(Rollfill::ScenarioBuild.yi)

  t.assert_equal([0, 8, 8, 8, 0, 4], desk.values, 'materialized values')

  row0 = desk.cell(0)
  t.assert(row0.synthetic_zero?, 'row 0 is a manufactured zero')
  t.assert_equal(:jia, row0.origin.order_id, 'row 0 zero owned by jia')

  row2 = desk.cell(2)
  t.assert_equal(8, row2.value, 'row 2 value 8')
  t.assert(row2.observation?, 'row 2 sourced from an observation')
  t.assert_equal(1, row2.origin.row, 'row 2 supplied by original row 1')
  t.assert_equal(:jia, row2.writer.order_id, 'row 2 written by jia')

  row4 = desk.cell(4)
  t.assert(row4.synthetic_zero?, 'row 4 is a zero yi made with no supply')
  t.assert_equal(:yi, row4.origin.order_id, 'row 4 zero owned by yi')
end

RollfillTest.group('scenario: withdraw jia, yi stays valid') do |t|
  desk = Rollfill::ScenarioBuild.build_desk
  desk.approve(Rollfill::ScenarioBuild.jia)
  desk.approve(Rollfill::ScenarioBuild.yi)
  version_with_both = desk.ledger.events.size
  desk.withdraw(:jia)

  t.assert_nil(desk.value(0), 'row 0 returns to missing')
  t.assert_equal([nil, 8, 8, 8, 0, 4], desk.values, 'values after withdrawal')

  row2 = desk.cell(2)
  t.assert_equal(8, row2.value, 'row 2 still shows 8')
  t.assert_equal(3, row2.origin.row, 'row 2 provenance switches to row 3')
  t.assert_equal(:yi, row2.writer.order_id, 'row 2 now written by yi')
  t.assert_equal([:yi], row2.chain, 'row 2 chain is yi only')

  row4 = desk.cell(4)
  t.assert(row4.synthetic_zero?, 'row 4 keeps its manufactured zero')
  t.assert_equal(:yi, row4.origin.order_id, 'row 4 evidence still belongs to yi')

  lineage = desk.lineage(2)
  t.assert_equal(Origin::OBSERVATION, lineage.root[:kind], 'lineage root kind')
  t.assert_equal(3, lineage.root[:row], 'lineage root is original row 3')
  t.assert_equal([:yi], lineage.fill_chain, 'lineage fill chain')

  diff = desk.diff(0..5, from_seq: version_with_both,
    to_seq: desk.ledger.events.size)
  rows = diff.map(&:row)
  t.assert_equal([0, 2], rows, 'diff reports cleared row 0 and switched row 2')
  t.assert_equal(:cleared, diff.first.kind, 'row 0 cleared')
  t.assert_equal(:provenance_changed, diff.last.kind,
    'row 2 same value, changed provenance')
end

RollfillTest.group('scenario: bing cannot replace an existing zero') do |t|
  desk = Rollfill::ScenarioBuild.build_desk
  desk.approve(Rollfill::ScenarioBuild.jia)
  desk.approve(Rollfill::ScenarioBuild.yi)
  desk.withdraw(:jia)
  desk.approve(Rollfill::ScenarioBuild.bing)

  row4 = desk.cell(4)
  t.assert_equal(0, row4.value, 'row 4 stays zero')
  t.assert(row4.synthetic_zero?, 'row 4 zero is still manufactured, not observed')
  t.assert_equal(:yi, row4.origin.order_id, 'bing does not steal row 4 provenance')
  t.assert_equal(:yi, row4.writer.order_id, 'bing never wrote row 4')

  t.assert_equal(4, desk.cell(5).value, 'row 5 untouched observed 4')
end

RollfillTest.group('scenario: observed zero vs manufactured zero') do |t|
  synthetic_desk = Rollfill::ScenarioBuild.build_desk
  synthetic_desk.approve(Rollfill::ScenarioBuild.yi)
  synthetic_cell = synthetic_desk.cell(4)

  observed_desk = Desk.new('col_ctrl')
  {1 => 8, 3 => 8, 4 => 0, 5 => 4}.each do |row, value|
    observed_desk.add_observation(row, value)
  end
  observed_desk.approve(Rollfill::ScenarioBuild.yi)
  observed_cell = observed_desk.cell(4)

  t.assert_equal(0, synthetic_cell.value, 'synthetic value is 0')
  t.assert_equal(0, observed_cell.value, 'observed value is 0')
  t.assert(synthetic_cell.synthetic_zero?, 'control A: manufactured zero')
  t.assert(observed_cell.observation?, 'control B: genuine observed zero')
  t.assert_equal(4, observed_cell.origin.row, 'observed zero points at row 4')
  t.assert(observed_cell.origin != synthetic_cell.origin,
    'origins are not equal despite equal values')
end

RollfillTest.group('scenario: historical version keeps withdrawn ticket lineage') do |t|
  desk = Rollfill::ScenarioBuild.build_desk
  desk.approve(Rollfill::ScenarioBuild.jia)
  after_jia_seq = desk.ledger.events.size
  desk.approve(Rollfill::ScenarioBuild.yi)
  desk.withdraw(:jia)

  old = desk.snapshot(after_jia_seq)
  old_row2 = old.cell(2)
  t.assert_equal(1, old_row2.origin.row, 'old version row 2 came from row 1')
  t.assert_equal(:jia, old_row2.writer.order_id, 'old version writer was jia')

  old_lineage = old.lineage(2)
  t.assert_equal([:jia], old_lineage.fill_chain, 'old lineage chain jia')
  t.assert_equal(1, old_lineage.writes.size, 'one write recorded in old version')
  t.assert_nil(old.cell(4), 'row 4 did not exist before yi in old version')
end
