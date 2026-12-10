# frozen_string_literal: true

require 'spec_helper'
require_relative 'audit_dbf_helper'

RSpec.describe 'two-shift checkpoint reconciliation' do # rubocop:disable RSpec/SpecFilePathFormat
  describe 'single old shift with items A, B, C' do
    let(:table) do
      AuditDbfHelper.build([
        ['A', 'T', ' ', 4],
        ['B', ' ', 'T', 6],
        ['C', 'F', ' ', 9]
      ])
    end

    let(:ledger) do
      DBF::Audit.ledger(gates: 2, shifts: [:old]).tap do |book|
        %w[A B C].each_with_index do |item, index|
          book.register_item(item, table.record(index)['UNITS'],
                             source: {roll: 'roll-1', physical_row: index})
          book.add_table_entry(table, shift: :old, item_number: item, row: index,
                               source: {roll: 'roll-1', physical_row: index})
        end
      end
    end

    context 'with the two pass manifests (two passes per gate)' do
      subject(:result) do
        ledger.dup.tap do |book|
          book.add_slip(shift: :old, gate: 0, count: 2, source: 'slip-g1')
          book.add_slip(shift: :old, gate: 1, count: 2, source: 'slip-g2')
        end.reconcile
      end

      it 'confirms B on both gates, rules C out, and leaves A pending' do
        groups = result.classification(:old)
        expect(groups[:both_pass].to_a).to eq %w[B]
        expect(groups[:must_fail].to_a).to eq %w[C]
        expect(groups[:pending].to_a).to eq %w[A]
      end

      it 'bounds the passing units between 6 and 10 with realizing histories' do
        range = result.unit_range(:old)
        expect(range.values_at(:min, :max)).to eq [6, 10]
        passing_min = range[:min_witness].both_pass_items(:old, %w[A B C], 2)
        passing_max = range[:max_witness].both_pass_items(:old, %w[A B C], 2)
        expect(passing_min).to eq %w[B]
        expect(passing_max.sort).to eq %w[A B]
      end

      it 'gives A two shared histories, one passing both gates and one not' do
        witnesses = result.pending_witnesses(:old, 'A')
        expect(witnesses[:pass_witness].both_pass?(:old, 'A', 2)).to be(true)
        expect(witnesses[:fail_witness].both_pass?(:old, 'A', 2)).to be(false)
      end

      it 'keeps the raw reason for every false the ordinary read reports' do
        expect(DBF::Audit::LogicalCell.false_reason(table, 0, 1)).to eq(:blank)
        expect(DBF::Audit::LogicalCell.false_reason(table, 2, 0)).to eq(:recorded_false)
      end
    end

    context 'after adding the explicit C failure manifest' do
      subject(:result) do
        ledger.dup.tap do |book|
          book.add_slip(shift: :old, gate: 0, count: 2)
          book.add_slip(shift: :old, gate: 1, count: 2)
          book.add_slip(shift: :old, gate: 1, items: ['C'], result: :fail, source: 'slip-C-fail')
        end.reconcile
      end

      it 'leaves only A and B confirmed, totalling 10 units' do
        groups = result.classification(:old)
        expect(groups[:both_pass].to_a.sort).to eq %w[A B]
        expect(groups[:must_fail].to_a).to eq %w[C]
        expect(groups[:pending]).to be_empty
        expect(result.unit_range(:old).values_at(:min, :max)).to eq [10, 10]
      end
    end

    it 'counts a recopy of B into another roll as one physical item' do
      book = ledger.dup
      book.add_entry(shift: :old, item_number: 'B', cells: [:blank, :true], units: 6,
                     source: {roll: 'roll-2', physical_row: 7})
      book.add_slip(shift: :old, gate: 0, count: 2)
      book.add_slip(shift: :old, gate: 1, count: 1, items: %w[B B], source: 'dup-slip')
      result = book.reconcile
      expect(result.feasible?).to be(true)
      expect(result.classification(:old)[:both_pass].to_a).to eq %w[B]
      expect(book.provenance('B')).to include(
        {shift: :old, roll: 'roll-1', physical_row: 1},
        {shift: :old, roll: 'roll-2', physical_row: 7}
      )
    end

    it 'rejects a recopy whose cells disagree with the original' do
      expect do
        ledger.dup.add_entry(shift: :old, item_number: 'B', cells: [:false, :false])
      end.to raise_error(DBF::Error, /disagrees/)
    end
  end

  describe 'two shifts with only A and B' do
    def build_ledger(permissions)
      DBF::Audit.ledger(gates: 2, shifts: [:early, :late]).tap do |book|
        %w[A B].each do |item|
          book.register_item(item, 1, source: {roll: 'roll-x', physical_row: item == 'A' ? 0 : 1})
          book.add_entry(shift: :early, item_number: item, cells: [:true, :blank])
          book.add_entry(shift: :late, item_number: item, cells: [:true, :blank])
        end
        book.add_slip(shift: :early, gate: 1, count: 1, source: 'early-g2')
        book.add_slip(shift: :late, gate: 1, count: 0, source: 'late-g2')
        permissions.each { |item, gate| book.permit_reinspection(item, gate) }
      end
    end

    context 'when only A may re-inspect gate two' do
      subject(:result) { build_ledger([['A', 1]]).reconcile }

      it 'is feasible and forces the early pass to be A, with neither passing late' do
        expect(result.feasible?).to be(true)
        early = result.joint_histories.map { |history| history.items_passing_gate(:early, 1, %w[A B]).sort }.uniq
        late = result.joint_histories.map { |history| history.items_passing_gate(:late, 1, %w[A B]).sort }.uniq
        expect(early).to eq [%w[A]]
        expect(late).to eq [[]]
      end

      it 'classifies A as the early both-pass item and both as late failures' do
        expect(result.classification(:early)[:both_pass].to_a).to eq %w[A]
        expect(result.classification(:late)[:must_fail].to_a.sort).to eq %w[A B]
      end

      it 'still lists early=B as feasible per shift, but never in a joint history' do
        standalone = result.standalone(:early)
        expect(standalone.passing_gate_options(1).sort).to eq [%w[A], %w[B]].sort
        expect(result.joint_histories.none? { |history| history.passes_gate?(:early, 'B', 1) }).to be(true)
      end
    end

    context 'when neither item has re-inspection permission' do
      subject(:result) { build_ledger([]).reconcile }

      it 'cannot be explained by one shared history' do
        expect(result.feasible?).to be(false)
      end

      it 'names the two gate-two slips and the missing B permission as the blocker' do
        blockers = result.blockers
        expect(blockers.map { |blocker| blocker[:kind] }.uniq).to eq [:slip]
        core = blockers.first[:conflicting_slips]
        expect(core.map { |slip| slip[:shift] }.sort).to eq [:early, :late]
        expect(blockers.first[:reinspection_scope]).to include(item: 'B', gate: 1)
      end

      it 'keeps a redundant, satisfiable slip out of the minimal conflict core' do
        book = build_ledger([])
        book.add_slip(shift: :early, gate: 0, items: ['A'], source: 'redundant')
        core = book.reconcile.blockers.first[:conflicting_slips]
        expect(core.map { |slip| slip[:gate] }.uniq).to eq [1]
        expect(core.map { |slip| slip[:source] }).to_not include('redundant')
      end
    end

    context 'when both items may re-inspect gate two' do
      subject(:result) { build_ledger([['A', 1], ['B', 1]]).reconcile }

      it 'witnesses both early explanations inside shared histories' do
        expect(result.feasible?).to be(true)
        options = result.joint_histories
          .map { |history| history.items_passing_gate(:early, 1, %w[A B]).sort }
          .uniq.sort
        expect(options).to eq [%w[A], %w[B]].sort
      end

      it 'keeps every witness spanning both shifts' do
        witness = result.unit_range(:early)[:min_witness]
        expect(witness.to_h.keys.sort).to eq [:early, :late]
      end
    end
  end

  describe 'diagnostics and reporting' do
    def one_item_ledger
      DBF::Audit.ledger(gates: 1, shifts: [:early, :late]).tap do |book|
        book.register_item('A', 5)
        book.add_entry(shift: :early, item_number: 'A', cells: [:true])
        book.add_entry(shift: :late, item_number: 'A', cells: [:false])
      end
    end

    it 'reports a recorded field conflict when carry-over cannot bridge T and F' do
      result = one_item_ledger.reconcile
      expect(result.feasible?).to be(false)
      expect(result.blockers).to contain_exactly(
        include(kind: :field, item: 'A', gate: 0, reason: :conflicting_results_without_reinspection)
      )
    end

    it 'clears the field blocker once re-inspection is permitted' do
      book = one_item_ledger
      book.permit_reinspection('A', 0)
      expect(book.reconcile.feasible?).to be(true)
    end

    it 'renders a feasible summary with classifications, unit bounds, and witnesses' do
      book = DBF::Audit.ledger(gates: 1, shifts: [:s])
      book.register_item('A', 4)
      book.add_entry(shift: :s, item_number: 'A', cells: [:blank])
      report = book.reconcile.summary
      expect(report[:feasible]).to be(true)
      expect(report[:shifts][:s][:classification]).to eq(pending: ['A'])
      expect(report[:shifts][:s][:units]).to eq(min: 0, max: 4)
      expect(report[:shifts][:s][:pending_witnesses]['A']).to include(:pass_witness, :fail_witness)
    end

    it 'renders blockers in the summary when no history exists' do
      report = one_item_ledger.reconcile.summary
      expect(report[:feasible]).to be(false)
      expect(report[:blockers].first[:kind]).to eq(:field)
    end

    it 'deduplicates identical histories by value' do
      book = DBF::Audit.ledger(gates: 1, shifts: [:s])
      book.register_item('A', 1)
      book.add_entry(shift: :s, item_number: 'A', cells: [:true])
      histories = book.reconcile.joint_histories
      expect(histories.map { |history| history.dup }.uniq.size).to eq(1)
      expect(histories.first).to eq(histories.first.dup)
      expect(Set.new(histories).size).to eq(histories.size)
    end

    it 'classifies items inside a standalone shift view' do
      book = DBF::Audit.ledger(gates: 1, shifts: [:early, :late])
      book.register_item('A', 1)
      book.register_item('B', 1)
      book.add_entry(shift: :early, item_number: 'A', cells: [:true])
      book.add_entry(shift: :early, item_number: 'B', cells: [:blank])
      book.add_entry(shift: :late, item_number: 'A', cells: [:true])
      book.add_entry(shift: :late, item_number: 'B', cells: [:false])
      view = book.reconcile.standalone(:early)
      expect(view.feasible?).to be(true)
      expect(view.classification[:both_pass].to_a).to eq ['A']
      expect(view.classification[:pending].to_a).to eq ['B']
      late_view = book.reconcile.standalone(:late)
      expect(late_view.classification[:both_pass].to_a).to eq ['A']
      expect(late_view.classification[:must_fail].to_a).to eq ['B']
    end

    it 'bounds the achievable failures when a fail manifest cannot hold' do
      book = DBF::Audit.ledger(gates: 1, shifts: [:early, :late])
      book.register_item('A', 1)
      book.register_item('B', 1)
      book.add_entry(shift: :early, item_number: 'A', cells: [:true])
      book.add_entry(shift: :early, item_number: 'B', cells: [:true])
      book.add_entry(shift: :late, item_number: 'A', cells: [:blank])
      book.add_entry(shift: :late, item_number: 'B', cells: [:blank])
      book.add_slip(shift: :late, gate: 0, count: 1, result: :fail)
      blocker = book.reconcile.blockers.first
      expect(blocker[:result]).to eq(:fail)
      expect(blocker[:achievable]).to eq(min: 0, max: 0)
    end

    it 'raises when classifications are requested for an infeasible ledger' do
      expect { one_item_ledger.reconcile.classification(:early) }.to raise_error(DBF::Error, /no shared history/)
    end
  end
end
