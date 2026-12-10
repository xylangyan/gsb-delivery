# encoding: utf-8

require 'spec_helper'
require 'hocon/handover'

module Hocon
  module Handover
    RSpec.describe Sheet do
      let(:declarations) do
        [
          { name: 'A', ordinal: 1, source: 'base.conf',   target: 'B' },
          { name: 'B', ordinal: 2, source: 'site-x.conf', target: 'C' },
          { name: 'C', ordinal: 3, source: 'site-y.conf', target: TERMINAL }
        ]
      end
      let(:sheet) { Sheet.new(:current, declarations) }

      it 'indexes stages by both name and ordinal' do
        expect(sheet.stage_by_name('B').source).to eq('site-x.conf')
        expect(sheet.stage_by_ordinal(2).name).to eq('B')
        expect(sheet.resolve('B').name).to eq('B')
        expect(sheet.resolve(2).name).to eq('B')
      end

      it 'keeps every name and source independently queryable' do
        declarations.each do |d|
          stage = sheet.stage_by_name(d[:name])
          expect(stage.source).to eq(d[:source])
          expect(sheet.source_of(d[:name])).to eq(d[:source])
        end
      end

      it 'traces declared transitions through to the terminal' do
        expect(sheet.trace('A').map(&:name)).to eq(%w[A B C])
        expect(sheet.trace('A').last).to be_terminal
      end

      it 'raises on an unknown name or ordinal' do
        expect { sheet.stage_by_name('ZZ') }.to raise_error(SheetError, /unknown business stage/)
        expect { sheet.stage_by_ordinal(9) }.to raise_error(SheetError, /no stage carrying ordinal/)
      end

      it 'rejects duplicate stage names' do
        declarations << { name: 'B', ordinal: 4, source: 'z', target: TERMINAL }
        expect { Sheet.new(:x, declarations) }.to raise_error(SheetError, /duplicate stage name/)
      end

      it 'rejects two sources claiming the same ordinal, naming both' do
        declarations << { name: 'D', ordinal: 2, source: 'z', target: TERMINAL }
        expect { Sheet.new(:x, declarations) }.to raise_error(SheetError, /claimed by both/)
      end

      it 'rejects non one-based ordinals and missing sources' do
        bad = [{ name: 'A', ordinal: 0, source: 'a', target: TERMINAL }]
        expect { Sheet.new(:x, bad) }.to raise_error(SheetError, /one-based/)
        no_source = [{ name: 'A', ordinal: 1, source: '', target: TERMINAL }]
        expect { Sheet.new(:x, no_source) }.to raise_error(SheetError, /needs a config source/)
      end

      it 'rejects a transition pointing at an unknown stage' do
        bad = [{ name: 'A', ordinal: 1, source: 'a', target: 'GHOST' }]
        expect { Sheet.new(:x, bad) }.to raise_error(SheetError, /targets unknown/)
      end

      it 'raises DispatchError carrying the partial history on a loop' do
        cyclic = [
          { name: 'X', ordinal: 1, source: 'a', target: 'Y' },
          { name: 'Y', ordinal: 2, source: 'b', target: 'X' }
        ]
        err = begin
          Sheet.new(:x, cyclic).trace('X')
        rescue DispatchError => e
          e
        end
        expect(err).to be_a(DispatchError)
        expect(err.history.map(&:name)).to eq(%w[X Y])
      end
    end
  end
end
