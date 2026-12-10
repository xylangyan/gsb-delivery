# encoding: utf-8

require 'spec_helper'
require 'hocon/handover'

module Hocon
  module Handover
    RSpec.describe 'Hocon::Handover facade' do
      # The exact situation from the handover narrative:
      #   * two shifts share one collection config, layered per site
      #   * the name-based shift reconnects by business stage name
      #   * the ordinal-based shift only trusts the manifest ordinal it holds
      #   * after a resign, the ordinal opens a different station on the new edition
      let(:engine) do
        Hocon::Handover.build(
          previous: [
            { name: 'ingest', ordinal: 1, source: 'core/base.conf',     target: 'validate' },
            { name: 'validate', ordinal: 2, source: 'site-a/validate.conf', target: 'publish' },
            { name: 'publish', ordinal: 3, source: 'site-a/publish.conf', target: TERMINAL }
          ],
          current: [
            { name: 'ingest', ordinal: 1, source: 'core/base.conf',     target: 'enrich' },
            { name: 'enrich', ordinal: 2, source: 'site-b/enrich.conf', target: 'validate' },
            { name: 'validate', ordinal: 3, source: 'site-a/validate.conf', target: 'publish' },
            { name: 'publish', ordinal: 4, source: 'site-a/publish.conf', target: TERMINAL }
          ],
          changes: [
            { id: 'c1', kind: :transition, ref: 'validate',
              allowed: %w[publish enrich], fee: 4 },
            { id: 'c2', kind: :ordinal, ref: 'validate',
              allowed: [2, 3], fee: 1 }
          ]
        )
      end
      let(:registry) { engine.instance_variable_get(:@registry) }

      it 'keeps names and sources queryable in both editions' do
        %w[ingest validate publish].each do |name|
          expect(registry.name_resolution(name).keys).to contain_exactly(
            Registry::PREVIOUS, Registry::CURRENT
          )
          expect(registry.previous.source_of(name)).to be_a(String)
        end
      end

      it 'reproduces the wrong-station hazard for the ordinal shift' do
        at_two = registry.declarations_at(2)
        expect(at_two[Registry::PREVIOUS][:name]).to eq('validate')
        expect(at_two[Registry::CURRENT][:name]).to eq('enrich')
        # Both contending sources remain individually traceable.
        expect(at_two.values.map { |d| d[:source] }).to contain_exactly(
          'site-a/validate.conf', 'site-b/enrich.conf'
        )
      end

      it 'delivers a correct handover through every required station' do
        request = DispatchRequest.new(start: 'ingest',
                                      required: %w[validate publish])
        history = engine.feasible_walk(request)
        expect(history.map(&:stage)).to eq(%w[ingest validate publish])
        expect(history.last.target).to eq(TERMINAL)
      end

      it 'tenders the cheapest release both shifts reopen to the same route' do
        request = DispatchRequest.new(start: 'ingest',
                                      required: %w[validate publish])
        winner = engine.tender(request)
        name_route = winner.trace('ingest').map(&:stage)
        ordinal = winner.reopen_by_name('ingest').ordinal
        ordinal_route = winner.trace(ordinal).map(&:stage)
        expect(ordinal_route).to eq(name_route)
        # The current edition already delivers the whole route for free.
        expect(winner.fee).to eq(0)
      end

      it 'emits a traceable conflict and retains the prior edition when undeliverable' do
        impossible = DispatchRequest.new(start: 'validate', required: %w[enrich])
        error = begin
          engine.tender(impossible)
        rescue TenderConflict => e
          e
        end
        expect(error.retained_version).to eq(Registry::PREVIOUS)
        expect(error.conflicts).not_to be_empty
        sample = error.conflicts.first
        expect(sample).to have_key(:reason)
        expect(sample[:evidence][:ordinal_drift]).not_to be_empty
      end
    end
  end
end
