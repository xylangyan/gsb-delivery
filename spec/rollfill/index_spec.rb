# frozen_string_literal: true

require_relative 'test_helper'
require_relative '../../lib/rollfill'

include Rollfill

RollfillTest.group('index: month-old volume keeps disjoint ticket cells stable') do |t|
  rng = Random.new(1109)
  desk = Desk.new('month_volume')
  (0...40).each do |row|
    desk.add_observation(row, rng.rand(1..9)) if (row % 3).zero?
  end
  desk.approve(FillOrder.new(:old_far, FillOrder::FORWARD, 0, 9))
  desk.approve(FillOrder.new(:old_mid, FillOrder::BACKWARD, 12, 20))
  desk.approve(FillOrder.new(:old_gap, FillOrder::FORWARD, 24, 32))

  far_cells = (0..9).map { |row| desk.cell(row) }
  far_hist = (0..9).map { |row| desk.index.history(row).map(&:to_h) }
  far_ids = far_cells.map(&:object_id)

  desk.withdraw(:old_mid)
  desk.add_observation(15, 6)

  t.assert_equal(far_cells, (0..9).map { |row| desk.cell(row) },
    'far ticket cells unchanged after a mid-volume withdrawal')
  t.assert_equal(far_ids, (0..9).map { |row| desk.cell(row).object_id },
    'far ticket cell objects were never rebuilt')
  t.assert_equal(far_hist, (0..9).map { |row| desk.index.history(row).map(&:to_h) },
    'far ticket histories unchanged')

  gap_cells = (24..32).map { |row| desk.cell(row) }
  t.assert_equal(gap_cells, (24..32).map { |row| desk.cell(row) },
    'other disjoint ticket stays queryable through the short window')
end

RollfillTest.group('index: new measurement only recomputes reachable window') do |t|
  desk = Desk.new('window')
  desk.add_observation(0, 5)
  desk.approve(FillOrder.new(:chain_a, FillOrder::FORWARD, 0, 3))
  desk.approve(FillOrder.new(:chain_b, FillOrder::FORWARD, 3, 6))
  desk.approve(FillOrder.new(:lonely, FillOrder::BACKWARD, 8, 9))

  lonely_before = desk.cell(9)
  desk.add_observation(2, 1)

  full = Materializer.new(desk.ledger)
  (0..9).each do |row|
    t.assert_equal(full.cell(row), desk.cell(row), "row #{row} matches full replay")
  end
  t.assert_equal(lonely_before.object_id, desk.cell(9).object_id,
    'lonely ticket cell untouched by an observation outside its range')
end

RollfillTest.group('ledger: NaN measurements are rejected for clean archives') do |t|
  ledger = Ledger.new('nan')
  t.assert_raises(ArgumentError, 'NaN rejected') do
    ledger.add_observation(0, Float::NAN)
  end
  ledger.add_missing_range(0, 0)
  t.assert_equal(1, ledger.events.size, 'missing row archived as a range instead')
end
