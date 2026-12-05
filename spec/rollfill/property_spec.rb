# frozen_string_literal: true

require_relative 'test_helper'
require_relative '../../lib/rollfill'
include Rollfill

module Rollfill
  # Randomized invariant: after every ledger mutation the incremental index
  # must equal a fresh full replay, including provenance and row histories.
  module PropertyRun
    N_ROWS = 8

    def self.run(seed, steps, test_case)
      rng = Random.new(seed)
      desk = Desk.new("prop_#{seed}")
      order_pool = (0...6).map { |index| :"o#{index}" }
      known = []

      steps.times do
        mutate(desk, rng, order_pool, known)
        assert_equivalent(desk, test_case)
      end
    end

    def self.mutate(desk, rng, order_pool, known)
      choice = rng.rand(10)
      case choice
      when 0..3
        row = rng.rand(N_ROWS)
        value = rng.rand(3).zero? ? 0 : rng.rand(1..9)
        desk.add_observation(row, value)
      when 4..7
        id = order_pool[rng.rand(order_pool.size)]
        first = rng.rand(N_ROWS)
        last = rng.rand(first...N_ROWS)
        direction = rng.rand(2).zero? ? FillOrder::FORWARD : FillOrder::BACKWARD
        if known.include?(id)
          desk.reapprove(FillOrder.new(id, direction, first, last))
        else
          desk.approve(FillOrder.new(id, direction, first, last))
          known << id
        end
      when 8
        first = rng.rand(N_ROWS - 1)
        desk.add_missing_range(first, rng.rand(first...N_ROWS))
      else
        withdrawable = known
        desk.withdraw(withdrawable[rng.rand(withdrawable.size)]) unless
          withdrawable.empty?
      end
    rescue Ledger::Conflict, ArgumentError
      retry
    end

    def self.assert_equivalent(desk, test_case)
      full = Materializer.new(desk.ledger)
      max_row = desk.index.rows.end
      (0..max_row).each do |row|
        compare_cells(full, desk, row, test_case)
        compare_history(full, desk, row, test_case)
      end
      desk.index.snapshot.order_states.each_key do |order_id|
        next unless desk.index.snapshot.order_states[order_id][:status] == :active

        test_case.assert(desk.verify_ticket(order_id),
          "seed daru check for #{order_id}")
      end
    end

    def self.compare_cells(full, desk, row, test_case)
      expected = full.cell(row)
      actual = desk.cell(row)
      test_case.assert_equal(expected, actual, "cell row #{row}")
      test_case.assert_equal(full.value(row), desk.value(row), "value row #{row}")
    end

    def self.compare_history(full, desk, row, test_case)
      expected = full.history[row].map(&:to_h)
      actual = desk.index.history(row).map(&:to_h)
      test_case.assert_equal(expected, actual, "history row #{row}")
    end
  end
end

RollfillTest.group('property: incremental index equals full replay') do |t|
  12.times do |seed|
    Rollfill::PropertyRun.run(seed * 31 + 7, 60, t)
  end
end

RollfillTest.group('property: disjoint tickets survive an unrelated withdrawal') do |t|
  rng = Random.new(2026)
  desk = Rollfill::Desk.new('disjoint')
  (0...10).each { |row| desk.add_observation(row, rng.rand(1..9)) if rng.rand(2).zero? }
  desk.approve(Rollfill::FillOrder.new(:far, Rollfill::FillOrder::FORWARD, 0, 2))
  desk.approve(Rollfill::FillOrder.new(:near, Rollfill::FillOrder::BACKWARD, 5, 7))

  frozen = desk.cell(1)
  frozen_history = desk.index.history(1).map(&:to_h)
  desk.withdraw(:near)

  t.assert_equal(frozen, desk.cell(1), 'disjoint cell untouched')
  t.assert_equal(frozen_history, desk.index.history(1).map(&:to_h),
    'disjoint history untouched')
end
