# frozen_string_literal: true

require_relative 'test_helper'
require_relative '../../lib/rollfill'
include Rollfill
require 'tmpdir'

RollfillTest.group('edge: backward fill with no supply manufactures zeros') do |t|
  desk = Rollfill::Desk.new('b')
  desk.add_observation(3, 5)
  desk.approve(Rollfill::FillOrder.new(:z, Rollfill::FillOrder::BACKWARD, 0, 2))
  (0..2).each do |row|
    cell = desk.cell(row)
    t.assert(cell.synthetic_zero?, "row #{row} synthetic zero")
    t.assert_equal(:z, cell.origin.order_id, "row #{row} same owning order")
    t.assert_equal([:z], cell.chain, "row #{row} chain")
  end
end

RollfillTest.group('edge: observed zero is borrowed as a normal supply') do |t|
  desk = Rollfill::Desk.new('z')
  desk.add_observation(0, 0)
  desk.approve(Rollfill::FillOrder.new(:f, Rollfill::FillOrder::FORWARD, 0, 3))
  (1..3).each do |row|
    cell = desk.cell(row)
    t.assert(cell.observation?, "row #{row} traces to observed zero")
    t.assert_equal(0, cell.origin.row, "row #{row} origin row 0")
    t.assert_equal(0, cell.value, "row #{row} value zero")
  end
  t.assert_nil(desk.cell(0).writer, 'observed row has no fill writer')
end

RollfillTest.group('edge: interleaved short orders read prior fills') do |t|
  desk = Rollfill::Desk.new('i')
  desk.add_observation(0, 9)
  desk.approve(Rollfill::FillOrder.new(:a, Rollfill::FillOrder::FORWARD, 0, 2))
  desk.approve(Rollfill::FillOrder.new(:b, Rollfill::FillOrder::FORWARD, 2, 4))

  t.assert_equal(9, desk.cell(4).value, 'b borrows the 9 a carried into row 2')
  t.assert_equal([:a, :b], desk.cell(4).chain, 'chain records both orders')
  t.assert_equal(0, desk.cell(4).origin.row, 'ultimate origin is row 0')

  writes = desk.index.history(4)
  t.assert_equal(1, writes.size, 'row 4 written once')
  t.assert_equal(:b, writes.first.order_id, 'written by b')
end

RollfillTest.group('edge: missing range archives no cells') do |t|
  desk = Rollfill::Desk.new('m')
  desk.add_missing_range(0, 4)
  desk.add_observation(5, 7)
  t.assert_nil(desk.value(0), 'missing range stays missing')
  t.assert_equal(7, desk.value(5), 'observation after missing range')
end

RollfillTest.group('edge: direct observation lineage has no writer') do |t|
  desk = Rollfill::Desk.new('o')
  desk.add_observation(2, 6)
  hash = desk.lineage(2).to_h
  t.assert_nil(hash[:writer], 'observation cell reports no fill writer')
  t.assert_equal([], hash[:fill_chain], 'observation cell has empty fill chain')
  t.assert_equal(Origin::OBSERVATION, hash[:root][:kind], 'root is the observation')
  t.assert_equal(:missing, desk.lineage(9).to_h[:status],
    'missing row lineage stays queryable')
end

RollfillTest.group('edge: diff distinguishes value change and provenance change') do |t|
  desk = Rollfill::Desk.new('d')
  desk.add_observation(1, 8)
  desk.add_observation(3, 2)
  desk.approve(Rollfill::FillOrder.new(:a, Rollfill::FillOrder::FORWARD, 0, 3))
  seq_a = desk.ledger.events.size
  desk.add_observation(0, 5)
  desk.withdraw(:a)
  desk.approve(Rollfill::FillOrder.new(:b, Rollfill::FillOrder::FORWARD, 0, 3))

  changes = desk.diff(0..3, from_seq: seq_a).map { |change| [change.row, change.kind] }
  t.assert(changes.include?([0, :value_changed]), 'row 0 value changed by new observation')
  t.assert(changes.include?([2, :provenance_changed]),
    'row 2 keeps value but switches source after re-adjudication')
end

RollfillTest.group('edge: ledger conflict validation') do |t|
  ledger = Rollfill::Ledger.new('c')
  order = Rollfill::FillOrder.new(:a, Rollfill::FillOrder::FORWARD, 0, 1)
  ledger.approve(order)
  t.assert_raises(Rollfill::Ledger::Conflict, 'double seq rejected') do
    ledger.approve(order, seq: 1)
  end
  t.assert_raises(Rollfill::Ledger::Conflict, 'withdraw unknown rejected') do
    ledger.withdraw(:ghost)
  end
  t.assert_raises(Rollfill::Ledger::Conflict, 're-approve without reapprove rejected') do
    ledger.approve(order)
  end
  t.assert_raises(ArgumentError, 'bad direction rejected') do
    Rollfill::FillOrder.new(:x, :sideways, 0, 1)
  end
end

RollfillTest.group('edge: persistence roundtrip preserves lineage') do |t|
  Dir.mktmpdir do |dir|
    path = File.join(dir, 'ledger.json')
    desk = Rollfill::Desk.new('p')
    desk.add_observation(2, 6)
    desk.approve(Rollfill::FillOrder.new(:a, Rollfill::FillOrder::BACKWARD, 0, 2))
    desk.withdraw(:a)
    desk.reapprove(Rollfill::FillOrder.new(:a,
      Rollfill::FillOrder::FORWARD, 0, 2))
    desk.save(path)

    loaded = Rollfill::Desk.load(path)
    t.assert_equal(desk.values, loaded.values, 'values survive reload')
    (0..2).each do |row|
      t.assert_equal(desk.cell(row), loaded.cell(row), "cell row #{row} survives reload")
      t.assert_equal(desk.index.history(row).map(&:to_h),
        loaded.index.history(row).map(&:to_h),
        "history row #{row} survives reload")
    end
  end
end

RollfillTest.group('edge: daru single-shot cross check') do |t|
  t.assert_equal([0, 0, 3, 3, 9, 9],
    Rollfill::DaruCheck.rolling_fillna([nil, nil, 3, nil, 9, nil], :forward),
    'forward mirrors Daru seed-0 behavior')
  t.assert_equal([3, 3, 3, 9, 9, 0],
    Rollfill::DaruCheck.rolling_fillna([nil, nil, 3, nil, 9, nil], :backward),
    'backward mirrors Daru seed-0 behavior')

  desk = Rollfill::Desk.new('v')
  desk.add_observation(1, 4)
  desk.approve(Rollfill::FillOrder.new(:a, Rollfill::FillOrder::FORWARD, 0, 3))
  desk.approve(Rollfill::FillOrder.new(:b, Rollfill::FillOrder::BACKWARD, 2, 5))
  t.assert(desk.verify_ticket(:a), 'ticket a matches a Daru single shot')
  t.assert(desk.verify_ticket(:b), 'ticket b matches a Daru single shot')
end
