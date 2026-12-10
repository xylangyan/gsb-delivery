# frozen_string_literal: true

require 'spec_helper'
require_relative 'audit_dbf_helper'

RSpec.describe DBF::Audit::LogicalCell do
  let(:table) do
    AuditDbfHelper.build([
      ['A', 'T', ' ', 4],
      ['B', ' ', 'T', 6],
      ['C', 'F', 'N', 9],
      ['D', 'y', '?', 2]
    ])
  end

  describe '.read' do
    it 'reads recorded true bytes as :true' do
      expect(described_class.read(table, 0, 0)).to eq(:true)
      expect(described_class.read(table, 3, 0)).to eq(:true)
    end

    it 'reads recorded false bytes as :false' do
      expect(described_class.read(table, 2, 0)).to eq(:false)
      expect(described_class.read(table, 2, 1)).to eq(:false)
    end

    it 'reads a blank cell as :blank rather than false' do
      expect(described_class.read(table, 0, 1)).to eq(:blank)
      expect(described_class.read(table, 1, 0)).to eq(:blank)
    end

    it 'treats a question mark as an unrecorded conclusion' do
      expect(described_class.read(table, 3, 1)).to eq(:blank)
    end

    it 'raises on a missing gate' do
      expect { described_class.read(table, 0, 2) }.to raise_error(DBF::Error)
    end

    it 'raises on a deleted record' do
      deleted_table = AuditDbfHelper.build([['A', 'T', 'T', 1]], deleted: [0])
      expect { described_class.read(deleted_table, 0, 0) }.to raise_error(DBF::Error)
    end
  end

  describe '.false_reason' do
    it 'distinguishes a recorded F from a blank the boolean cast hides' do
      expect(described_class.false_reason(table, 2, 0)).to eq(:recorded_false)
      expect(described_class.false_reason(table, 0, 1)).to eq(:blank)
      expect(described_class.false_reason(table, 1, 0)).to eq(:blank)
    end
  end

  describe 'ordinary DBF boolean read' do
    it 'collapses both F and blank to false, motivating the raw read' do
      expect(table.record(0)['GATE2']).to be(false)
      expect(table.record(2)['GATE1']).to be(false)
      expect(table.record(0)['GATE1']).to be(true)
    end
  end

  describe 'DBF::Table#raw_record' do
    it 'returns record bytes without the deletion flag and type casts' do
      raw = table.raw_record(0)
      expect(raw.encoding).to eq(Encoding::ASCII_8BIT)
      expect(raw.bytesize).to eq(table.record_length - 1)
      expect(raw.getbyte(6)).to eq('T'.ord)
      expect(raw.getbyte(7)).to eq(' '.ord)
    end

    it 'returns nil for a deleted or out-of-range record' do
      deleted_table = AuditDbfHelper.build([['A', 'T', 'T', 1]], deleted: [0])
      expect(deleted_table.raw_record(0)).to be_nil
      expect(table.raw_record(99)).to be_nil
      expect(table.raw_record(-1)).to be_nil
    end
  end
end
