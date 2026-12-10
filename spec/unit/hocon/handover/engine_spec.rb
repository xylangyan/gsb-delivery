# encoding: utf-8

require 'spec_helper'
require 'hocon/handover'

module Hocon
  module Handover
    RSpec.describe Engine do
      # Previous edition ends at B; the current edition adds a current-only
      # station C after B while keeping B's name (its ordinal moves).
      def build_registry
        previous = Sheet.new(Registry::PREVIOUS, [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
          { name: 'B', ordinal: 2, source: 'site-x.conf', target: TERMINAL }
        ])
        current = Sheet.new(Registry::CURRENT, [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
          { name: 'B', ordinal: 3, source: 'site-x.conf', target: 'C' },
          { name: 'C', ordinal: 4, source: 'site-y.conf', target: TERMINAL }
        ])
        Registry.new(previous: previous, current: current)
      end

      context 'feasible walk across both editions' do
        let(:engine) { Engine.new(build_registry, ChangeOrder.new([])) }

        it 'delivers through the stations required by the sign-off' do
          history = engine.feasible_walk(DispatchRequest.new(start: 'A', required: %w[B]))
          expect(history.first.stage).to eq('A')
          expect(history.map(&:stage)).to include('B')
          expect(history.last.target).to eq(TERMINAL)
        end

        it 'switches editions mid-handover to reach a current-only station' do
          history = engine.feasible_walk(
            DispatchRequest.new(start: 'A', required: %w[B C])
          )
          expect(history.map(&:stage)).to eq(%w[A B C])
          expect(history.find { |s| s.stage == 'C' }.edition).to eq(Registry::CURRENT)
        end

        it 'raises DispatchError with a reproducible partial history on failure' do
          error = begin
            engine.feasible_walk(DispatchRequest.new(start: 'Z'))
          rescue DispatchError => e
            e
          end
          expect(error).to be_a(DispatchError)
          expect(error.history).to eq([])
        end

        it 'reports a loop as a dispatch failure carrying the loop in history' do
          cyclic = [
            { name: 'X', ordinal: 1, source: 'a', target: 'Y' },
            { name: 'Y', ordinal: 2, source: 'b', target: 'X' }
          ]
          eng = Engine.new(
            Registry.new(
              previous: Sheet.new(Registry::PREVIOUS, cyclic),
              current: Sheet.new(Registry::CURRENT, cyclic)
            ),
            ChangeOrder.new([])
          )
          error = begin
            eng.feasible_walk(DispatchRequest.new(start: 'X'))
          rescue DispatchError => e
            e
          end
          expect(error.message).to match(/loops back/)
          expect(error.history.map(&:stage)).to eq(%w[X Y])
        end
      end

      context 'tender with change items and fees' do
        # Both editions end at B; C exists in both but is unreachable unless a
        # paid transition item reroutes B to C.
        let(:registry) do
          stages = [
            { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
            { name: 'B', ordinal: 2, source: 'site-x.conf', target: TERMINAL },
            { name: 'C', ordinal: 3, source: 'site-y.conf', target: TERMINAL }
          ]
          Registry.new(
            previous: Sheet.new(Registry::PREVIOUS, stages),
            current: Sheet.new(Registry::CURRENT, stages.map(&:dup))
          )
        end
        let(:order) do
          ChangeOrder.new([
            { id: 'pricey', kind: :transition, ref: 'B', allowed: %w[C], fee: 7 },
            { id: 'cheap',  kind: :transition, ref: 'B', allowed: %w[C], fee: 2 }
          ])
        end
        let(:engine) { Engine.new(registry, order) }
        let(:request) { DispatchRequest.new(start: 'A', required: %w[B C]) }

        it 'rejects free releases that miss a required sign-off' do
          free = Release.new(registry, Registry::CURRENT, order, {})
          expect(engine.deliverable?(free, request)).to be(false)
        end

        it 'picks the lowest-fee release both shifts can reopen into the route' do
          winner = engine.tender(request)
          expect(winner.fee).to eq(2.0)
          expect(winner.adopted.keys).to eq(%w[cheap])
          by_name = winner.trace('A').map(&:stage)
          held = winner.reopen_by_name('A').ordinal
          expect(winner.trace(held).map(&:stage)).to eq(by_name)
          expect(by_name).to eq(%w[A B C])
        end
      end

      context 'no release usable by both shifts' do
        it 'raises TenderConflict with traceable evidence and retains previous' do
          previous = Sheet.new(Registry::PREVIOUS, [
            { name: 'A', ordinal: 1, source: 'a', target: TERMINAL }
          ])
          current = Sheet.new(Registry::CURRENT, [
            { name: 'A', ordinal: 1, source: 'a', target: TERMINAL },
            { name: 'Q', ordinal: 2, source: 'q', target: TERMINAL }
          ])
          order = ChangeOrder.new([
            { id: 'o', kind: :ordinal, ref: 'A', allowed: [2], fee: 3 }
          ])
          engine = Engine.new(
            Registry.new(previous: previous, current: current), order
          )

          error = begin
            engine.tender(DispatchRequest.new(start: 'A', required: %w[Q]))
          rescue TenderConflict => e
            e
          end
          expect(error).to be_a(TenderConflict)
          expect(error.retained_version).to eq(Registry::PREVIOUS)
          expect(error.conflicts).not_to be_empty
          expect(error.conflicts.first[:evidence]).to have_key(:source_contention)
          expect(error.conflicts.first[:adopted]).to be_a(Hash)
        end
      end
    end
  end
end
