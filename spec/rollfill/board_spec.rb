# frozen_string_literal: true

require_relative 'test_helper'
require_relative '../../lib/rollfill'
require 'tmpdir'

include Rollfill

RollfillTest.group('board: one ticket selects segments on several columns') do |t|
  board = Board.new
  board.add_observation(:price, 1, 8)
  board.add_observation(:qty, 3, 5)
  board.approve(:t1, FillOrder::FORWARD,
    price: 0..2, qty: 1..4)

  t.assert_equal([0, 8, 8], board.values(:price), 'price segment filled')
  t.assert_equal(5, board.cell(:qty, 4).value, 'qty borrows observed 5')
  t.assert_equal(:t1, board.lineage(:qty, 4).fill_chain.first,
    'same ticket id recorded on the second column')

  board.withdraw(:t1)
  t.assert_nil(board.value(:price, 0), 'withdrawal clears price segment')
  t.assert_nil(board.value(:qty, 4), 'withdrawal clears qty segment too')
  t.assert_equal(8, board.value(:price, 1), 'observations survive on both columns')
  t.assert_equal(5, board.value(:qty, 3), 'qty observation survives')
end

RollfillTest.group('board: re-adjudication and directory persistence') do |t|
  Dir.mktmpdir do |dir|
    board = Board.new
    board.add_observation(:a, 2, 2)
    board.add_observation(:b, 2, 9)
    board.approve(:t1, FillOrder::FORWARD, a: 0..2, b: 0..2)
    board.withdraw(:t1)
    board.reapprove(:t1, FillOrder::BACKWARD, a: 0..2)
    board.save(dir)

    loaded = Board.load(dir)
    t.assert_equal(board.values(:a), loaded.values(:a), 'column a reloaded')
    t.assert_equal(board.values(:b), loaded.values(:b), 'column b reloaded')
    t.assert_nil(loaded.value(:b, 0), 'b keeps the withdrawn state')
    t.assert_equal(2, loaded.value(:a, 1), 'a keeps the re-approved backward fill')
  end
end
