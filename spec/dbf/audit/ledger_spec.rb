# frozen_string_literal: true

require 'spec_helper'

RSpec.describe DBF::Audit::Ledger do
  let(:ledger) { DBF::Audit.ledger(gates: 2, shifts: [:early, :late]) }

  before do
    %w[A B].each do |item|
      ledger.register_item(item, 3, source: {roll: 'roll-1', physical_row: item == 'A' ? 0 : 1})
      ledger.add_entry(shift: :early, item_number: item, cells: [:blank, :blank])
      ledger.add_entry(shift: :late, item_number: item, cells: [:blank, :blank])
    end
  end

  it 'validates gate and shift references' do
    expect { ledger.add_entry(shift: :night, item_number: 'A', cells: [:true, :true]) }
      .to raise_error(DBF::Error, /unknown shift/)
    expect { ledger.add_entry(shift: :early, item_number: 'A', cells: [:true]) }
      .to raise_error(DBF::Error, /cells must be 2/)
    expect { ledger.add_slip(shift: :early, gate: 9, count: 1) }.to raise_error(DBF::Error, /unknown gate/)
    expect { ledger.permit_reinspection('A', 9) }.to raise_error(DBF::Error, /unknown gate/)
    expect { ledger.add_slip(shift: :early, gate: 0, count: 1, result: :maybe) }
      .to raise_error(DBF::Error, /pass or :fail/)
    expect { ledger.add_slip(shift: :early, gate: 0) }.to raise_error(DBF::Error, /count or an item list/)
  end

  it 'exposes slips for one shift and gate' do
    ledger.add_slip(shift: :early, gate: 0, count: 1, source: 'one')
    ledger.add_slip(shift: :late, gate: 0, count: 1, source: 'two')
    expect(ledger.slips_for(:early, 0).map(&:source)).to eq %w[one]
  end

  it 'rejects a slip naming an item outside the ledger' do
    ledger.add_slip(shift: :early, gate: 0, items: ['Z'])
    expect { ledger.reconcile }.to raise_error(DBF::Error, /unknown item Z/)
  end

  it 'requires every shift to cover every item' do
    partial = DBF::Audit.ledger(gates: 2, shifts: [:early, :late])
    partial.add_entry(shift: :early, item_number: 'A', cells: [:true, :true])
    expect { partial.reconcile }.to raise_error(DBF::Error, /missing entries/)
  end

  it 'dedupes identical recopies but preserves both provenance locations' do
    ledger.add_entry(shift: :early, item_number: 'A', cells: [:blank, :blank],
                     source: {roll: 'roll-2', physical_row: 5})
    expect(ledger.entries(:early).map(&:item_number)).to eq %w[A B]
    expect(ledger.provenance('A').size).to eq 2
  end

  it 'looks up units per item rather than across the whole ledger' do
    other = DBF::Audit.ledger(gates: 1, shifts: [:s])
    other.add_entry(shift: :s, item_number: 'X', cells: [:true], units: 100)
    other.add_entry(shift: :s, item_number: 'Y', cells: [:true], units: 7)
    expect(other.units_of('Y')).to eq 7
  end

  describe 'carry-over without re-inspection permission' do
    it 'shares one variable across shifts even when both cells are blank' do
      ledger.add_slip(shift: :early, gate: 0, count: 1)
      ledger.add_slip(shift: :late, gate: 0, count: 1)
      result = ledger.reconcile
      expect(result.feasible?).to be(true)
      result.joint_histories.each do |history|
        %w[A B].each do |item|
          expect(history.gate_value(:early, item, 0)).to eq(history.gate_value(:late, item, 0))
        end
      end
    end

    it 'blocks a later change at a gate without permission' do
      ledger.add_slip(shift: :early, gate: 0, count: 2)
      ledger.add_slip(shift: :late, gate: 0, count: 0)
      expect(ledger.reconcile.feasible?).to be(false)
    end

    it 'allows the change once permission exists and keeps the early record intact' do
      %w[A B].each { |item| ledger.permit_reinspection(item, 0) }
      ledger.add_slip(shift: :early, gate: 0, count: 2)
      ledger.add_slip(shift: :late, gate: 0, count: 0)
      result = ledger.reconcile
      expect(result.feasible?).to be(true)
      history = result.joint_histories.first
      expect(history.gate_value(:early, 'A', 0)).to be(true)
      expect(history.gate_value(:late, 'A', 0)).to be(false)
    end
  end

  describe 'recorded cells are never rewritten' do
    it 'keeps an early T after a permitted later F' do
      book = DBF::Audit.ledger(gates: 2, shifts: [:early, :late])
      book.permit_reinspection('A', 1)
      book.add_entry(shift: :early, item_number: 'A', cells: [:true, :true])
      book.add_entry(shift: :late, item_number: 'A', cells: [:true, :false])
      history = book.reconcile.joint_histories.first
      expect(history.gate_value(:early, 'A', 1)).to be(true)
      expect(history.gate_value(:late, 'A', 1)).to be(false)
    end

    it 'freezes histories against mutation through the returned copy' do
      history = ledger.reconcile.joint_histories.first
      original = history.gate_value(:early, 'A', 0)
      copy = history.to_h
      copy[:early]['A'][0] = !original
      expect(history.gate_value(:early, 'A', 0)).to eq(original)
    end
  end

  describe '#dup' do
    it 'lets the copy add slips without mutating the original' do
      copy = ledger.dup
      copy.add_slip(shift: :early, gate: 0, count: 1)
      expect(ledger.slips).to be_empty
      expect(copy.slips.size).to eq 1
    end
  end
end
