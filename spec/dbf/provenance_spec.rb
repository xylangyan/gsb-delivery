# frozen_string_literal: true

require 'spec_helper'
require 'tempfile'

RSpec.describe DBF::Provenance do # rubocop:disable RSpec/SpecFilePathFormat
  Ops = DBF::Provenance::Ops unless defined?(Ops)

  def volume(name, rows)
    DBF::Provenance::Volume.new(name, rows)
  end

  def original(database, row)
    DBF::Provenance::Identity.original(database, row)
  end

  # Minimal dBase III file: one C(10) field, rows in physical order.
  def build_dbf(path, values, deleted: [])
    field_length = 10
    record_length = 1 + field_length
    header_length = 32 + 32 + 1
    header = [0x03, 26, 12, 6, values.size, header_length, record_length].pack('C4 V v2') + ("\x00" * 20)
    descriptor = 'VALUE'.ljust(11, "\x00") + 'C' + ("\x00" * 4) + [field_length, 0].pack('C2') + ("\x00" * 14)
    body = values.each_with_index.map { |value, i| (deleted.include?(i) ? '*' : ' ') + value.ljust(field_length) }.join
    File.binwrite(path, header + descriptor + "\x0D" + body + "\x1A")
  end

  describe DBF::Provenance::Identity do
    it 'keeps records with identical bytes distinguishable' do
      expect(original(:main, 0)).to_not eq original(:main, 1)
    end

    it 'never equates an appended record with a purged original' do
      expect(DBF::Provenance::Identity.appended(:main, 1)).to_not eq original(:main, 0)
    end

    it 'reports its kind' do
      expect(original(:main, 0)).to be_original
      expect(DBF::Provenance::Identity.appended(:main, 1)).to be_appended
    end
  end

  describe 'the handover voucher allowing two old operations (交班单)' do
    let(:ledger) do
      DBF::Provenance::Ledger.new.tap do |l|
        l.add_database(:main, [
          volume('v0', [[true, 'X'], [false, 'X'], [false, 'X']]),
          volume('v1', [[false, 'X'], [false, 'X']])
        ])
        l.pack(:main, 0, alternatives: [
          [Ops::Recall.new(0), Ops::Delete.new(1)], # recall 0, delete 1, then pack
          [] # pack directly
        ])
      end
    end

    it 'leaves the first packed row ambiguous between originals 0 and 1' do
      candidates = ledger.solve.correspondence(:main, 1)[0].candidates
      expect(candidates).to eq [original(:main, 0), original(:main, 1)]
    end

    it 'always maps the second packed row to original row 2' do
      expect(ledger.solve.correspondence(:main, 1)[1].identity).to eq original(:main, 2)
    end

    it 'has no original established as removed yet' do
      expect(ledger.solve.removed_originals(:main)).to be_empty
    end

    it 'reports exactly the ambiguous row as pending' do
      pending = ledger.solve.pending(:main)
      expect(pending.size).to eq 1
      expect(pending.first.volume).to eq 1
      expect(pending.first.start_row).to eq 0
      expect(pending.first.end_row).to eq 0
      expect(pending.first.candidates).to eq [original(:main, 0), original(:main, 1)]
    end

    it 'describes each feasible history as its chosen alternatives' do
      descriptions = ledger.solve.courses.map(&:description)
      expect(descriptions.size).to eq 2
      expect(descriptions.flatten).to all(match(/alternative [01]/))
    end

    context 'when a genuine receipt records modifying original row 1 to Y' do
      before do
        ledger.add_database(:main, [
          volume('v0', [[true, 'X'], [false, 'X'], [false, 'X']]),
          volume('v1', [[false, 'X'], [false, 'X']]),
          volume('v2', [[false, 'Y'], [false, 'X']])
        ])
        ledger.add_receipt(database: :main, transition: 1, ops: [Ops::ModifyRef.new('v0', 1, 'Y')])
      end

      it 'eliminates the recall-0-delete-1 course' do
        expect(ledger.solve.courses.size).to eq 1
      end

      it 'establishes that original row 1 moved to the new row 0' do
        expect(ledger.solve.correspondence(:main, 1)[0].identity).to eq original(:main, 1)
      end

      it 'reads back the final volume with original row 1 carrying Y' do
        final = ledger.solve.correspondence(:main, 2)
        expect(final.map(&:identity)).to eq [original(:main, 1), original(:main, 2)]
      end

      it 'establishes original row 0 as removed' do
        expect(ledger.solve.removed_originals(:main)).to eq [original(:main, 0)]
      end

      it 'leaves nothing pending' do
        expect(ledger.solve.pending(:main)).to be_empty
      end
    end
  end

  describe 'an append-then-delete receipt that leaves the archive at X, X' do
    let(:ledger) do
      DBF::Provenance::Ledger.new.tap do |l|
        l.add_database(:main, [
          volume('v0', [[true, 'X'], [false, 'X'], [false, 'X']]),
          volume('v1', [[false, 'X'], [false, 'X']]),
          volume('v2', [[false, 'X'], [false, 'X']])
        ])
        l.pack(:main, 0, alternatives: [
          [Ops::Recall.new(0), Ops::Delete.new(1)],
          []
        ])
        l.add_receipt(database: :main, transition: 1, ops: [Ops::Append.new('Y'), Ops::Delete.new(2)])
      end
    end

    it 'keeps both original candidates for the first row' do
      candidates = ledger.solve.correspondence(:main, 1)[0].candidates
      expect(candidates).to eq [original(:main, 0), original(:main, 1)]
    end

    it 'never lets the appended Y impersonate an original' do
      final = ledger.solve.correspondence(:main, 2)
      expect(final.flat_map(&:candidates)).to all(be_original)
    end

    it 'still has no original established as removed' do
      expect(ledger.solve.removed_originals(:main)).to be_empty
    end

    it 'answers a 待核 query with two histories that read back every volume' do
      verification = ledger.solve.verify(:main, volume: 1, row: 0)
      expect(verification.candidates).to eq [original(:main, 0), original(:main, 1)]
      expect(verification.courses.size).to eq 2
      expect(verification.courses.map { |course| course.identity_at(:main, 1, 0) }).to contain_exactly(original(:main, 0), original(:main, 1))
      verification.courses.each do |course|
        expect(course.volume_map(:main, 2).size).to eq 2
      end
    end

    it 'rejects a 待核 query for a row outside the volume' do
      expect { ledger.solve.verify(:main, volume: 1, row: 9) }.to raise_error(ArgumentError)
    end
  end

  describe 'one pack order covering two databases of the same batch (共用签选格)' do
    let(:main_volumes) do
      [
        volume('m0', [[true, 'X'], [false, 'X'], [false, 'X']]),
        volume('m1', [[false, 'X'], [false, 'X']])
      ]
    end
    let(:sub_volumes) do
      [
        volume('s0', [[false, 'P'], [false, 'Q']]),
        volume('s1', [[false, 'P'], [false, 'Q']])
      ]
    end

    it 'forces the shared choice cell to take the same value in both databases' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, main_volumes)
      ledger.add_database(:sub, sub_volumes)
      ledger.add_pack_voucher(
        transitions: { main: 0, sub: 0 },
        alternatives: [
          { main: [Ops::Recall.new(0), Ops::Delete.new(1)], sub: [Ops::Delete.new(0)] },
          { main: [], sub: [] }
        ]
      )
      # sub's observed second volume only fits the second alternative, so
      # main's first row is established even though main's own data alone
      # would leave it ambiguous.
      expect(ledger.solve.courses.size).to eq 1
      expect(ledger.solve.correspondence(:main, 1)[0].identity).to eq original(:main, 1)
      expect(ledger.solve.correspondence(:sub, 1).map(&:identity)).to eq [original(:sub, 0), original(:sub, 1)]
    end

    it 'leaves main ambiguous when the databases pack under independent vouchers' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, main_volumes)
      ledger.add_database(:sub, sub_volumes)
      ledger.pack(:main, 0, alternatives: [[Ops::Recall.new(0), Ops::Delete.new(1)], []])
      ledger.pack(:sub, 0, alternatives: [[Ops::Delete.new(0)], []])
      expect(ledger.solve.correspondence(:main, 1)[0].candidates).to eq [original(:main, 0), original(:main, 1)]
    end
  end

  describe 'byte-identical rows' do
    it 'keeps same-value rows as distinct identity candidates' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, [
        volume('v0', [[false, 'X'], [false, 'X']]),
        volume('v1', [[false, 'X']])
      ])
      ledger.pack(:main, 0, alternatives: [[Ops::Delete.new(0)], [Ops::Delete.new(1)]])
      candidates = ledger.solve.correspondence(:main, 1)[0].candidates
      expect(candidates).to eq [original(:main, 0), original(:main, 1)]
      expect(candidates.first).to_not eq candidates.last
    end
  end

  describe 'a purged original' do
    it 'cannot be impersonated by appending the same values again' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, [
        volume('v0', [[true, 'X']]),
        volume('v1', []),
        volume('v2', [[false, 'X']])
      ])
      ledger.add_receipt(database: :main, transition: 1, ops: [Ops::Append.new('X')])
      final = ledger.solve.correspondence(:main, 2)
      expect(final[0].identity).to be_appended
      expect(final[0].identity).to_not eq original(:main, 0)
      expect(ledger.solve.removed_originals(:main)).to eq [original(:main, 0)]
    end

    it 'cannot be rewritten by a later correction, eliminating every history' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, [
        volume('v0', [[true, 'X']]),
        volume('v1', []),
        volume('v2', [])
      ])
      ledger.add_receipt(database: :main, transition: 1, ops: [Ops::ModifyRef.new(0, 0, 'Z')])
      expect(ledger.solve).to_not be_feasible
    end
  end

  describe 'incremental re-checks on a long archive' do
    let(:tail_rows) { (3..23).map { |i| [false, format('S%02d', i)] } }
    let(:ledger) do
      DBF::Provenance::Ledger.new.tap do |l|
        l.add_database(:archive, [
          volume('a0', [[true, 'X'], [false, 'X'], [false, 'X']] + tail_rows),
          volume('a1', [[false, 'X'], [false, 'X']] + tail_rows)
        ])
        l.pack(:archive, 0, alternatives: [
          [Ops::Recall.new(0), Ops::Delete.new(1)],
          []
        ])
        l.add_database(:other, [
          volume('o0', [[false, 'A'], [false, 'B']]),
          volume('o1', [[false, 'A'], [false, 'B']])
        ])
        l.pack(:other, 0, alternatives: [[], [Ops::Modify.new(0, 'A2')]])
      end
    end

    it 'collapses unchanged consecutive original rows into one segment' do
      segments = ledger.solve.segments(:archive, 1)
      expect(segments.size).to eq 2
      expect(segments.last.start_row).to eq 1
      expect(segments.last.end_row).to eq 22
      expect(segments.last.identities).to eq (2..23).map { |i| original(:archive, i) }
    end

    context 'when a supplementary receipt arrives' do
      before do
        ledger.solve
        ledger.add_database(:archive, [
          volume('a0', [[true, 'X'], [false, 'X'], [false, 'X']] + tail_rows),
          volume('a1', [[false, 'X'], [false, 'X']] + tail_rows),
          volume('a2', [[false, 'Y'], [false, 'X']] + tail_rows)
        ])
        ledger.add_receipt(database: :archive, transition: 1, ops: [Ops::ModifyRef.new('a0', 1, 'Y')])
        ledger.solve
      end

      it 'only re-examines the transitions the receipt actually shares a pack voucher with' do
        expect(ledger.stats[:simulated].uniq).to eq [['archive', 1]]
        expect(ledger.stats[:memo_hits]).to be_positive
      end

      it 'still establishes the full correspondence' do
        final = ledger.solve.correspondence(:archive, 2)
        expect(final.map(&:identity)).to eq (1..23).map { |i| original(:archive, i) }
      end

      it 'keeps the untouched tail as a single established segment' do
        segments = ledger.solve.segments(:archive, 2)
        expect(segments.size).to eq 1
        expect(segments.first.identities).to eq (1..23).map { |i| original(:archive, i) }
      end
    end
  end

  describe DBF::Provenance::Volume do
    it 'loads a DBF snapshot read-only, deletion flags included' do
      Tempfile.create(%w[ledger .dbf]) do |file|
        build_dbf(file.path, %w[X X X], deleted: [0])
        before = File.binread(file.path)
        volume = DBF::Provenance::Volume.from_dbf(file.path)
        expect(volume.rows.map(&:deleted)).to eq [true, false, false]
        expect(volume.signatures).to eq(['X'.ljust(10)] * 3)
        expect(volume.name).to eq File.basename(file.path, '.*')

        ledger = DBF::Provenance::Ledger.new
        ledger.add_database(:main, [volume, DBF::Provenance::Volume.new('v1', [[false, 'X'.ljust(10)], [false, 'X'.ljust(10)]])])
        ledger.pack(:main, 0, alternatives: [[Ops::Recall.new(0), Ops::Delete.new(1)], []])
        expect(ledger.solve.correspondence(:main, 1)[1].identity).to eq original(:main, 2)
        expect(File.binread(file.path)).to eq before
      end
    end
  end

  describe 'voucher validation' do
    it 'rejects an alternative referencing a database the voucher does not cover' do
      expect do
        DBF::Provenance::PackVoucher.new(transitions: { main: 0 }, alternatives: [{ ghost: [] }])
      end.to raise_error(ArgumentError)
    end

    it 'rejects two vouchers covering the same transition' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, [volume('v0', [[false, 'X']]), volume('v1', [[false, 'X']])])
      ledger.pack(:main, 0)
      ledger.pack(:main, 0)
      expect { ledger.solve }.to raise_error(ArgumentError)
    end

    it 'rejects a receipt for a transition the database does not have' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, [volume('v0', [[false, 'X']]), volume('v1', [[false, 'X']])])
      ledger.add_receipt(database: :main, transition: 5, ops: [])
      expect { ledger.solve }.to raise_error(ArgumentError)
    end

    it 'rejects an operation it does not know' do
      ledger = DBF::Provenance::Ledger.new
      ledger.add_database(:main, [volume('v0', [[false, 'X']]), volume('v1', [[false, 'X']])])
      ledger.add_receipt(database: :main, transition: 0, ops: ['bogus'])
      expect { ledger.solve }.to raise_error(ArgumentError)
    end
  end
end
