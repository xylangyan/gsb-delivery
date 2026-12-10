# encoding: utf-8

require 'spec_helper'
require 'hocon/handover'

module Hocon
  module Handover
    RSpec.describe Release do
      let(:previous) do
        Sheet.new(Registry::PREVIOUS, [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
          { name: 'B', ordinal: 2, source: 'site-x.conf', target: 'C' },
          { name: 'C', ordinal: 3, source: 'site-y.conf', target: TERMINAL }
        ])
      end
      let(:current) do
        Sheet.new(Registry::CURRENT, [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'D' },
          { name: 'D', ordinal: 2, source: 'site-d.conf', target: 'B' },
          { name: 'B', ordinal: 3, source: 'site-x.conf', target: 'C' },
          { name: 'C', ordinal: 4, source: 'site-y.conf', target: TERMINAL }
        ])
      end
      let(:registry) { Registry.new(previous: previous, current: current) }
      let(:order) do
        ChangeOrder.new([
          { id: 't1', kind: :transition, ref: 'B', allowed: [TERMINAL],     fee: 5 },
          { id: 'o1', kind: :ordinal,    ref: 'B', allowed: [2, 5],         fee: 2 },
          { id: 't2', kind: :transition, ref: 'A', allowed: [TERMINAL],     fee: 9 }
        ])
      end

      it 'costs nothing when no item is adopted' do
        release = Release.new(registry, Registry::CURRENT, order, {})
        expect(release.fee).to eq(0)
        expect(release.release_id).to eq('current')
      end

      it 'counts each adopted fee exactly once' do
        # On previous: B moves 2 -> 5 (free ordinal, no collision) and is
        # rerouted straight to the terminal. Fees 2 + 5 are counted once each.
        release = Release.new(registry, Registry::PREVIOUS, order,
                              { 'o1' => 5, 't1' => TERMINAL })
        expect(release.adopted.keys).to contain_exactly('o1', 't1')
        expect(release.fee).to eq(7.0)
      end

      it 'refuses to adopt the same item twice' do
        release = Release.new(registry, Registry::CURRENT, order, { 't1' => TERMINAL })
        expect { release.send(:adopt!, 't1', TERMINAL) }
          .to raise_error(ChangeOrderError, /only once/)
      end

      it 'refuses a value outside the allowed list' do
        expect { Release.new(registry, Registry::PREVIOUS, order, { 't1' => 'ZZ' }) }
          .to raise_error(ChangeOrderError, /not in allowed/)
      end

      it 'reopens through both the name handle and the ordinal handle' do
        release = Release.new(registry, Registry::CURRENT, order, {})
        expect(release.reopen_by_name('B').ordinal).to eq(3)
        expect(release.reopen_by_ordinal(3).name).to eq('B')
      end

      it 'records a reproducible history with source and declared target' do
        release = Release.new(registry, Registry::CURRENT, order, {})
        steps = release.trace('A')
        expect(steps.map(&:stage)).to eq(%w[A D B C])
        b_step = steps.find { |s| s.stage == 'B' }
        expect(b_step.source).to eq('site-x.conf')
        expect(b_step.target).to eq('C')
        expect(steps.last.target).to eq(TERMINAL)
      end

      it 'tags a step with the change item that overrode its transition' do
        # B originally targets C; t1 reroutes it straight to the terminal.
        release = Release.new(registry, Registry::CURRENT, order, { 't1' => TERMINAL })
        b_step = release.trace('A').find { |s| s.stage == 'B' }
        expect(b_step.via).to eq('t1')
        expect(b_step.target).to eq(TERMINAL)
      end

      it 'applies an ordinal override and surfaces a collision as a change error' do
        # On current, ordinal 2 already belongs to D; assigning B to 2 collides.
        expect do
          Release.new(registry, Registry::CURRENT, order, { 'o1' => 2 })
        end.to raise_error(ChangeOrderError, /claimed by both/)
      end

      it 'rejects an ordinal override that is itself off the allowed list' do
        expect do
          Release.new(registry, Registry::PREVIOUS, order, { 'o1' => 99 })
        end.to raise_error(ChangeOrderError)
      end

      it 'rejects a transition override to a stage unknown to the base edition' do
        ghost_order = ChangeOrder.new([
          { id: 'gx', kind: :transition, ref: 'A', allowed: %w[GHOST], fee: 1 }
        ])
        expect do
          Release.new(registry, Registry::PREVIOUS, ghost_order, { 'gx' => 'GHOST' })
        end.to raise_error(ChangeOrderError, /not a known stage/)
      end

      it 'allows an override that sends a stage straight to the terminal' do
        release = Release.new(registry, Registry::PREVIOUS, order, { 't2' => TERMINAL })
        steps = release.trace('A')
        expect(steps.map(&:stage)).to eq(%w[A])
        expect(steps.last.target).to eq(TERMINAL)
      end
    end
  end
end
