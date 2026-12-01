require 'spec_helper'

# 月结分类迁移：东西两店验收、日表余量、重叠小计矛盾与归档溯源。
# 这些示例与 scripts/acceptance_east_west.rb 描述同一份业务契约。
RSpec.describe 'Settlement monthly-close migration' do
  let(:east_dictionary) do
    Settlement::CodeDictionary.new(
      partition_id: 'P-EAST-NOV',
      entries: { 5 => { product: 'S', name: '常温商品', temperature: 'ambient' } }
    )
  end
  let(:west_dictionary) do
    Settlement::CodeDictionary.new(
      partition_id: 'P-WEST-NOV',
      entries: { 5 => { product: 'T', name: '冷藏商品', temperature: 'chilled' } }
    )
  end
  let(:east_partition) do
    Settlement::Partition.new(
      id: 'P-EAST-NOV', namespace: 'east', store: '东店', period: '2026-11',
      kind: :detail, dictionary: east_dictionary,
      rows: [
        { ref: 'E-ROW-1', old_category: 0, short_code: 5, quantity: 10 },
        { ref: 'E-ROW-2', old_category: 0, short_code: nil, quantity: 2 }
      ],
      empty_declarations: [
        { old_category: 1, quantity: 0, note: '东店旧类 1 本月业务真的为空' }
      ]
    )
  end
  let(:west_partition) do
    Settlement::Partition.new(
      id: 'P-WEST-NOV', namespace: 'west', store: '西店', period: '2026-11',
      kind: :detail, dictionary: west_dictionary,
      rows: [
        { ref: 'W-ROW-1', old_category: 0, short_code: 5, quantity: 8 },
        { ref: 'W-ROW-2', old_category: 0, short_code: 9, quantity: 1 }
      ]
    )
  end
  let(:crosswalk) do
    Settlement::CategoryCrosswalk.new([
      { scope: 'east', old_path: [0], new_path: ['X'], approved: true, approver: '类目委员会' },
      { scope: 'west', old_path: [0], new_path: ['X'], approved: true, approver: '类目委员会' },
      { scope: 'east', old_path: [1], new_path: ['Y'], approved: true }
    ])
  end
  let(:tree) do
    Settlement::NewCategoryTree.new(nodes: { 'X' => { name: '新类 X' }, 'Y' => { name: '新类 Y' } })
  end
  let(:result) do
    Settlement::LedgerBuilder.new(crosswalk: crosswalk, tree: tree)
                             .build(partitions: [east_partition, west_partition])
  end
  let(:ledger) { result.ledger }

  describe 'Daru categorical tables per partition' do
    it 'builds a Daru DataFrame with a CategoricalIndex keyed by store and code' do
      expect(east_partition.table).to be_a(Daru::DataFrame)
      expect(east_partition.table.index).to be_a(Daru::CategoricalIndex)
      expect(east_partition.table.index.categories).to include(['东店', 5])
    end

    it 'reads raw rows through the Daru filter interface' do
      expect(east_partition.code_rows(5)[:quantity].to_a).to eq([10])
      expect(west_partition.code_rows(5)[:quantity].to_a).to eq([8])
    end
  end

  describe 'partition-local short codes' do
    it 'resolves code 5 to ambient S in the east dictionary' do
      resolution = east_dictionary.resolve(5)
      expect(resolution).to be_resolved
      expect(resolution.product).to eq('S')
      expect(resolution.entry).to be_ambient
    end

    it 'resolves the same code 5 to chilled T in the west dictionary' do
      resolution = west_dictionary.resolve(5)
      expect(resolution.product).to eq('T')
      expect(resolution.entry).to be_chilled
    end

    it 'distinguishes missing code, unissued code and business empty' do
      expect(east_dictionary.resolve(nil).status).to eq(Settlement::STATUS_MISSING_CODE)
      expect(west_dictionary.resolve(9).status).to eq(Settlement::STATUS_UNISSUED_CODE)

      counts = ledger.code_state_counts
      expect(counts[Settlement::STATUS_MISSING_CODE]).to eq(1)
      expect(counts[Settlement::STATUS_UNISSUED_CODE]).to eq(1)
      expect(counts[Settlement::STATUS_BUSINESS_EMPTY]).to eq(1)
    end
  end

  describe 'approved crosswalk merge' do
    it 'maps both store class 0 keys to the new class X' do
      expect(crosswalk.map(scope: 'east', old_path: [0]).new_path).to eq(['X'])
      expect(crosswalk.map(scope: 'west', old_path: [0]).new_path).to eq(['X'])
    end

    it 'converts the two traceable rows into one new category with distinct products' do
      products = ledger.resolved_product_lines.sort_by(&:product)
      expect(products.map { |line| [line.new_category, line.product, line.quantity] }).to eq(
        [['X', 'S', 10], ['X', 'T', 8]]
      )
    end

    it 'keeps converted explicit records readable through Daru index and where' do
      frame = ledger.explicit_table
      expect(frame).to be_a(Daru::DataFrame)
      expect(frame.index).to be_a(Daru::CategoricalIndex)
      expect(frame.where(frame[:new_category].eq('X')).size).to eq(2)
      expect(frame.where(frame[:product].eq('S'))[:quantity].to_a).to eq([10])
      expect(frame.where(frame[:product].eq('T'))[:quantity].to_a).to eq([8])
      expect(frame.index.categories.sort).to eq([['X', 'S'], ['X', 'T']])
    end
  end

  describe 'remainders and finest resolved level' do
    it 'parks code-unknown quantities at the common parent X without product split' do
      missing = ledger.code_state_lines(Settlement::STATUS_MISSING_CODE).first
      unissued = ledger.code_state_lines(Settlement::STATUS_UNISSUED_CODE).first
      empty = ledger.code_state_lines(Settlement::STATUS_BUSINESS_EMPTY).first

      expect(missing).to have_attributes(quantity: 2, new_category: 'X', product: nil)
      expect(unissued).to have_attributes(quantity: 1, new_category: 'X', product: nil)
      expect(empty).to have_attributes(quantity: 0, new_category: 'Y',
                                       source_kind: Settlement::SOURCE_EMPTY)
    end

    it 'reports product as the finest determined level for X with 3 units unsupported' do
      report = ledger.resolution_report.find { |entry| entry[:node] == 'X' }
      expect(report[:finest_determined_level]).to eq(Settlement::GRAIN_PRODUCT)
      expect(report[:determined_at_product]).to eq(18)
      expect(report[:unsupported_remainder]).to eq(3)
      expect(report[:remainder_breakdown][Settlement::STATUS_MISSING_CODE]).to eq(2)
      expect(report[:remainder_breakdown][Settlement::STATUS_UNISSUED_CODE]).to eq(1)
      expect(report[:total_quantity]).to eq(21)
    end

    it 'reconciles against the original accounts with zero delta and separate frames' do
      report = ledger.reconcile(east_partition.reconciliation_accounts +
                                west_partition.reconciliation_accounts)
      expect(report).to be_conserved
      expect(report.differences).to be_empty
      expect(report.old_frame).to be_a(Daru::DataFrame)
      expect(report.new_frame).to be_a(Daru::DataFrame)

      east_zero = report.rows.find { |row| row.namespace == 'east' && row.old_category == '0' }
      west_zero = report.rows.find { |row| row.namespace == 'west' && row.old_category == '0' }
      expect(east_zero).to have_attributes(old_total: 12, new_total: 12, new_category: 'X')
      expect(west_zero).to have_attributes(old_total: 9, new_total: 9, new_category: 'X')
    end
  end

  describe 'daily category total with signed subcategory subtotals' do
    let(:daily) do
      Settlement::Partition.new(
        id: 'P-DAILY-1115', namespace: 'east', date: '2026-11-15', kind: :daily,
        rows: [{ ref: 'D-0', old_category: 0, quantity: 9 }]
      )
    end
    let(:signed_subs) do
      Settlement::Partition.new(
        id: 'P-SUB-1115', namespace: 'east', date: '2026-11-15',
        kind: :subtotals, signed: true, approver: '采购主管·王签',
        rows: [
          { ref: 'S-01', old_category: 0, old_subcategory: '01', quantity: 4 },
          { ref: 'S-02', old_category: 0, old_subcategory: '02', quantity: 3 }
        ]
      )
    end
    let(:daily_crosswalk) do
      Settlement::CategoryCrosswalk.new([
        { scope: 'east', old_path: [0], new_path: ['X'] },
        { scope: 'east', old_path: [0, '01'], new_path: ['X', 'A'] },
        { scope: 'east', old_path: [0, '02'], new_path: ['X', 'B'] }
      ])
    end

    it 'publishes only signed child rows and the arithmetic parent remainder' do
      built = Settlement::LedgerBuilder.new(crosswalk: daily_crosswalk)
                                        .build(partitions: [daily, signed_subs])
      lines = built.ledger.lines

      signed_a = lines.find { |line| line.old_path == %w[0 01] }
      signed_b = lines.find { |line| line.old_path == %w[0 02] }
      residual = lines.find { |line| line.status == Settlement::STATUS_RESIDUAL }

      expect(signed_a).to have_attributes(new_path: %w[X A], quantity: 4,
                                          status: Settlement::STATUS_SIGNED)
      expect(signed_b).to have_attributes(new_path: %w[X B], quantity: 3,
                                          status: Settlement::STATUS_SIGNED)
      expect(residual).to have_attributes(new_path: ['X'], quantity: 2)
      expect(lines.sum(&:quantity)).to eq(9)
      expect(lines).not_to include(have_attributes(product: 'S'))
      expect(lines).not_to include(have_attributes(product: 'T'))
    end

    it 'does not split a lone category total by recent product sales ratios' do
      built = Settlement::LedgerBuilder.new(crosswalk: daily_crosswalk).build(partitions: [daily])
      expect(built.ledger.lines.size).to eq(1)
      line = built.ledger.lines.first
      expect(line).to have_attributes(quantity: 9, grain: Settlement::GRAIN_CATEGORY,
                                      status: Settlement::STATUS_REPORTED,
                                      new_path: ['X'], product: nil)
      expect(built.ledger.explicit_table.size).to eq(0)
    end
  end

  describe 'overlapping subtotal conflicts' do
    let(:daily) do
      Settlement::Partition.new(
        id: 'P-DAILY-1115', namespace: 'east', date: '2026-11-15', kind: :daily,
        rows: [{ ref: 'D-0', old_category: 0, quantity: 9 }]
      )
    end
    let(:weekly_archive) do
      Settlement::ArchiveEntry.new(
        id: 'ARC-W46-1115', namespace: 'east', date: '2026-11-15',
        signed: false, participating_partition_ids: ['P-DAILY-1115'],
        lines: [{ old_path: [0], quantity: 9 }]
      )
    end
    let(:conflict_crosswalk) do
      Settlement::CategoryCrosswalk.new([{ scope: 'east', old_path: [0], new_path: ['X'] }])
    end

    it 'reports the conflicting partitions and the minimal verifiable scope' do
      builder = Settlement::LedgerBuilder.new(crosswalk: conflict_crosswalk)
      built = builder.build(partitions: [daily], archives: [weekly_archive])

      expect(built.conflict_report.count).to eq(1)
      conflict = built.conflict_report.conflicts.first
      expect(conflict.source_ids.sort).to eq(%w[ARC-W46-1115 P-DAILY-1115].sort)

      range = conflict.minimal_range(crosswalk: conflict_crosswalk)
      expect(range[:overlapping_partition_ids]).to eq(['P-DAILY-1115'])
      expect(range[:time_key]).to eq('2026-11-15')
      expect(range[:old_category_path]).to eq(['0'])
      expect(range[:new_category_path]).to eq(['X'])
    end

    it 'quarantines the duplicate so the remainder is counted once' do
      builder = Settlement::LedgerBuilder.new(crosswalk: conflict_crosswalk)
      built = builder.build(partitions: [daily], archives: [weekly_archive])
      expect(built.quarantined_fact_ids.size).to eq(1)
      expect(built.ledger.lines.sum(&:quantity)).to eq(9)
      expect(built.ledger.lines.find { |line| line.status == Settlement::STATUS_RESIDUAL }).to be_nil
    end

    it 'raises a report-bearing error from the strict builder' do
      builder = Settlement::LedgerBuilder.new(crosswalk: conflict_crosswalk)
      expect do
        builder.build!(partitions: [daily], archives: [weekly_archive])
      end.to raise_error(Settlement::OverlapConflictError) do |error|
        expect(error.report.count).to eq(1)
      end
    end
  end

  describe 'archive restoration with provenance' do
    it 'restores the approved subtotal and names the original participating partitions' do
      archive = Settlement::ArchiveEntry.new(
        id: 'ARC-OCT-CLASS0', namespace: 'monthly', period: '2026-10',
        approved: true, signed: true, approver: '月度核准委员会',
        participating_partition_ids: %w[P-EAST-OCT P-WEST-OCT],
        contributions: { 'P-EAST-OCT' => 60, 'P-WEST-OCT' => 40 },
        lines: [{ old_path: [0], quantity: 100 }]
      )
      registry = Settlement::ArchiveRegistry.new([archive])
      restored = registry.restore('ARC-OCT-CLASS0')

      expect(restored.quantity(path: [0])).to eq(100)
      expect(restored.participating_partition_ids).to eq(%w[P-EAST-OCT P-WEST-OCT])
      expect(restored.provenance[:contributions]).to eq('P-EAST-OCT' => 60, 'P-WEST-OCT' => 40)

      current_east = Settlement::Partition.new(
        id: 'P-EAST-NOV', namespace: 'east', period: '2026-11', kind: :detail,
        dictionary: Settlement::CodeDictionary.new(entries: { 5 => { product: 'S' } }),
        rows: [
          { ref: 'E1', old_category: 0, short_code: 5, quantity: 10 },
          { ref: 'E2', old_category: 0, short_code: nil, quantity: 2 }
        ]
      )
      current_west = Settlement::Partition.new(
        id: 'P-WEST-NOV', namespace: 'west', period: '2026-11', kind: :detail,
        dictionary: Settlement::CodeDictionary.new(entries: { 5 => { product: 'T' } }),
        rows: [
          { ref: 'W1', old_category: 0, short_code: 5, quantity: 8 },
          { ref: 'W2', old_category: 0, short_code: 9, quantity: 1 }
        ]
      )
      current_total = current_east.class_quantity(0) + current_west.class_quantity(0)
      expect(current_total).to eq(21)
      expect(restored.quantity(path: [0])).not_to eq(current_total)

      frame = registry.approved_frame
      expect(frame).to be_a(Daru::DataFrame)
      expect(frame[:quantity].to_a).to include(100)
      expect(
        frame.where(frame[:archive_id].eq('ARC-OCT-CLASS0'))[:quantity].to_a
      ).to eq([100])
    end
  end
end
