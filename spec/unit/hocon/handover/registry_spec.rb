# encoding: utf-8

require 'spec_helper'
require 'hocon/handover'

module Hocon
  module Handover
    RSpec.describe Registry do
      let(:previous) do
        Sheet.new(Registry::PREVIOUS, [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
          { name: 'B', ordinal: 2, source: 'site-x.conf', target: 'C' },
          { name: 'C', ordinal: 3, source: 'site-y.conf', target: TERMINAL }
        ])
      end

      # After resign: D is inserted at ordinal 2; B shifts to ordinal 3. Stage
      # names are preserved, which is exactly why the name-based shift keeps
      # connecting while the ordinal-based shift lands on a different station.
      let(:current) do
        Sheet.new(Registry::CURRENT, [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
          { name: 'D', ordinal: 2, source: 'site-d.conf', target: 'B' },
          { name: 'B', ordinal: 3, source: 'site-x.conf', target: 'C' },
          { name: 'C', ordinal: 4, source: 'site-y.conf', target: TERMINAL }
        ])
      end

      let(:registry) { Registry.new(previous: previous, current: current) }

      it 'reopens either edition' do
        expect(registry.previous).to equal(previous)
        expect(registry.current).to equal(current)
        expect(registry.reopen(Registry::PREVIOUS)).to equal(previous)
      end

      it 'lets the name-based shift resolve a renamed-position stage in both editions' do
        resolved = registry.name_resolution('B')
        expect(resolved[Registry::PREVIOUS].ordinal).to eq(2)
        expect(resolved[Registry::CURRENT].ordinal).to eq(3)
      end

      it 'shows the ordinal-based shift drifting into a different station' do
        resolved = registry.ordinal_resolution(2)
        expect(resolved[Registry::PREVIOUS].name).to eq('B')
        expect(resolved[Registry::CURRENT].name).to eq('D')
      end

      it 'keeps both contending sources at one position separately queryable' do
        at_two = registry.declarations_at(2)
        expect(at_two[Registry::PREVIOUS][:source]).to eq('site-x.conf')
        expect(at_two[Registry::CURRENT][:source]).to eq('site-d.conf')
        expect(at_two[Registry::PREVIOUS][:name]).to eq('B')
        expect(at_two[Registry::CURRENT][:name]).to eq('D')
      end

      it 'reports ordinal drift with both declarations' do
        drift = registry.ordinal_drift
        ordinals = drift.map { |d| d[:ordinal] }
        expect(ordinals).to include(2, 3)
        at_two = drift.find { |d| d[:ordinal] == 2 }
        expect(at_two[:stations].values).to contain_exactly('B', 'D')
        expect(at_two[:declarations][Registry::PREVIOUS][:source]).to eq('site-x.conf')
      end

      it 'marks a stage handover-safe only when known and valid in both editions' do
        expect(registry.handover_safe?('A')).to be(true)
        expect(registry.handover_safe?('B')).to be(true)
        expect(registry.handover_safe?('D')).to be(false) # missing from previous
        expect(registry.handover_safe?('GHOST')).to be(false)
      end

      it 'builds traceable evidence for an unsolvable tender' do
        evidence = registry.evidence
        expect(evidence[:ordinal_drift]).not_to be_empty
        contention = evidence[:source_contention].find { |c| c[:ordinal] == 2 }
        expect(contention[:declarations].keys).to contain_exactly(
          Registry::PREVIOUS, Registry::CURRENT
        )
      end

      it 'rejects an edition that is not a Sheet' do
        expect { Registry.new(previous: [], current: current) }
          .to raise_error(SheetError, /must be a Sheet/)
      end
    end
  end
end
