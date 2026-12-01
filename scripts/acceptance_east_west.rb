#!/usr/bin/env ruby
# frozen_string_literal: true

# 东西两店月结分类迁移 —— 端到端验收脚本。
#
# 用法：
#   ruby scripts/acceptance_east_west.rb
#
# 仅依赖 daru（及其 packable 依赖）与 Ruby 标准库。脚本内置了在
# GSB 本地 gem home 下加载 Ruby 自带 bundled gems（matrix/csv 等）的引导。
gem_dir = File.join(RbConfig::CONFIG['prefix'], 'lib/ruby/gems', RbConfig::CONFIG['ruby_version'])
Dir.glob(File.join(gem_dir, 'gems', '*', 'lib')).each do |path|
  $LOAD_PATH << path unless $LOAD_PATH.include?(path)
end
$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))

require 'settlement'

module Acceptance
  module_function

  @failures = 0
  @checks = 0

  def check(name, condition, detail = nil)
    @checks += 1
    if condition
      puts "  ✓ #{name}"
    else
      @failures += 1
      puts "  ✗ #{name}#{detail ? " -- #{detail.inspect}" : ''}"
    end
  end

  def section(title)
    puts "\n=== #{title} ==="
  end

  def run
    scenario_east_west_acceptance
    scenario_daily_total_and_signed_subtotals
    scenario_overlapping_subtotals_conflict
    scenario_archive_provenance_restore
    final_report
  rescue StandardError => error
    puts "\n[验收脚本异常] #{error.class}: #{error.message}"
    puts error.backtrace.first(12).join("\n")
    exit 2
  end

  # 第一次拿东西两店验收：类 0 同映新类 X；本地短码 5 分别是常温 S / 冷藏 T；
  # 普通缺码、旧字典未发码、业务真的为空三种状态可区分；总量与原账守恒。
  def scenario_east_west_acceptance
    section('场景一：东西两店首次验收（短码本地含义 + 三态 + 原账复核）')

    east_dictionary = Settlement::CodeDictionary.new(
      partition_id: 'P-EAST-NOV',
      entries: { 5 => { product: 'S', name: '常温商品', temperature: 'ambient' } }
    )
    west_dictionary = Settlement::CodeDictionary.new(
      partition_id: 'P-WEST-NOV',
      entries: { 5 => { product: 'T', name: '冷藏商品', temperature: 'chilled' } }
    )

    east = Settlement::Partition.new(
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
    west = Settlement::Partition.new(
      id: 'P-WEST-NOV', namespace: 'west', store: '西店', period: '2026-11',
      kind: :detail, dictionary: west_dictionary,
      rows: [
        { ref: 'W-ROW-1', old_category: 0, short_code: 5, quantity: 8 },
        { ref: 'W-ROW-2', old_category: 0, short_code: 9, quantity: 1 }
      ]
    )

    crosswalk = Settlement::CategoryCrosswalk.new([
      { scope: 'east', old_path: [0], new_path: ['X'], approved: true,
        approver: '类目委员会', approved_at: '2026-11-20', version: 3 },
      { scope: 'west', old_path: [0], new_path: ['X'], approved: true,
        approver: '类目委员会', approved_at: '2026-11-20', version: 3 },
      { scope: 'east', old_path: [1], new_path: ['Y'], approved: true,
        approver: '类目委员会', version: 3 }
    ])
    tree = Settlement::NewCategoryTree.new(nodes: {
      'X' => { name: '新类 X' }, 'Y' => { name: '新类 Y' }
    })

    check('东店小表是 Daru::DataFrame 且行索引为 Daru::CategoricalIndex',
          east.table.is_a?(Daru::DataFrame) && east.table.index.is_a?(Daru::CategoricalIndex))
    check('东店分类索引按 [门店, 短码] 建标签',
          east.table.index.categories.include?(['东店', 5]))
    check('Daru 过滤接口可按短码 5 读出东店那条明细',
          east.code_rows(5)[:quantity].to_a == [10])
    check('Daru 过滤接口可按短码 5 读出西店那条明细',
          west.code_rows(5)[:quantity].to_a == [8])

    check('东店本地字典把短码 5 解释为常温 S',
          east.dictionary.resolve(5).product == 'S' &&
            east.dictionary.resolve(5).entry.ambient?)
    check('西店本地字典把同一短码 5 解释为冷藏 T',
          west.dictionary.resolve(5).product == 'T' &&
            west.dictionary.resolve(5).entry.chilled?)
    check('普通缺码（行内无码）判为 missing_code',
          east.dictionary.resolve(nil).status == Settlement::STATUS_MISSING_CODE)
    check('旧字典未发码（有码 9 但字典无 9）判为 unissued_code',
          west.dictionary.resolve(9).status == Settlement::STATUS_UNISSUED_CODE)

    result = Settlement::LedgerBuilder.new(crosswalk: crosswalk, tree: tree)
                                       .build(partitions: [east, west])
    ledger = result.ledger

    check('构建无冲突/无问题/无映射缺口', result.ok?,
          "conflicts=#{result.conflict_report.count} problems=#{result.problems.size} gaps=#{result.mapping_gaps.size}")

    explicit = ledger.explicit_table
    check('已转换明确记录是 Daru::DataFrame 且带 CategoricalIndex',
          explicit.is_a?(Daru::DataFrame) && explicit.index.is_a?(Daru::CategoricalIndex))
    explicit_products = ledger.resolved_product_lines.sort_by(&:product)
    check('两条可追溯明细进同一新类 X、不同商品 S 与 T',
          explicit_products.map { |line| [line.new_category, line.product, line.quantity] } ==
            [['X', 'S', 10], ['X', 'T', 8]])
    check('转换后的明确记录仍可用 Daru where/索引读取（X 类 2 行）',
          explicit.where(explicit[:new_category].eq('X')).size == 2)
    check('转换后的明确记录可按商品 S 过滤回东店 10 件',
          explicit.where(explicit[:product].eq('S'))[:quantity].to_a == [10])
    check('转换后的明确记录可按商品 T 过滤回西店 8 件',
          explicit.where(explicit[:product].eq('T'))[:quantity].to_a == [8])
    check('分类索引类别包含 [X, S] 与 [X, T]',
          explicit.index.categories.sort == [['X', 'S'], ['X', 'T']])

    counts = ledger.code_state_counts
    check('三种状态在新账中分桶可区分',
          counts[Settlement::STATUS_MISSING_CODE] == 1 &&
            counts[Settlement::STATUS_UNISSUED_CODE] == 1 &&
            counts[Settlement::STATUS_BUSINESS_EMPTY] == 1,
          counts.to_h)
    missing_line = ledger.code_state_lines(Settlement::STATUS_MISSING_CODE).first
    unissued_line = ledger.code_state_lines(Settlement::STATUS_UNISSUED_CODE).first
    empty_line = ledger.code_state_lines(Settlement::STATUS_BUSINESS_EMPTY).first
    check('缺码 2 件留在共同上级 X（不挂商品）',
          missing_line.quantity == 2 && missing_line.new_category == 'X' && missing_line.product.nil?)
    check('未发码 1 件留在共同上级 X（不挂商品）',
          unissued_line.quantity == 1 && unissued_line.new_category == 'X' && unissued_line.product.nil?)
    check('业务真的为空是 qty=0 的显式行并映到新类 Y',
          empty_line.quantity == 0 && empty_line.new_category == 'Y' && empty_line.source_kind == Settlement::SOURCE_EMPTY)

    report = ledger.reconcile(east.reconciliation_accounts + west.reconciliation_accounts)
    check('新账与原账分开复核且全部守恒（delta=0）', report.conserved?, report.differences.map(&:to_h))
    east_zero = report.rows.find { |row| row.namespace == 'east' && row.old_category == '0' }
    west_zero = report.rows.find { |row| row.namespace == 'west' && row.old_category == '0' }
    east_one = report.rows.find { |row| row.namespace == 'east' && row.old_category == '1' }
    check('东店旧类 0 原账 12 = 新账 X 12（S10+缺码2）',
          east_zero.old_total == 12 && east_zero.new_total == 12 && east_zero.new_category == 'X')
    check('西店旧类 0 原账 9 = 新账 X 9（T8+未发码1）',
          west_zero.old_total == 9 && west_zero.new_total == 9 && west_zero.new_category == 'X')
    check('东店旧类 1 空业务原账 0 = 新账 Y 0',
          east_one.old_total == 0 && east_one.new_total == 0 && east_one.new_category == 'Y')
    check('原账复核帧与新账复核帧都是 Daru 表（可分开复核）',
          report.old_frame.is_a?(Daru::DataFrame) && report.new_frame.is_a?(Daru::DataFrame))

    x_report = ledger.resolution_report.find { |entry| entry[:node] == 'X' }
    check('X 最细已确定层级为商品（S/T 共 18 件）',
          x_report[:finest_determined_level] == Settlement::GRAIN_PRODUCT &&
            x_report[:determined_at_product] == 18)
    check('无依据余量 3 件留在上级 X（缺码2+未发码1）',
          x_report[:unsupported_remainder] == 3 &&
            x_report[:remainder_breakdown][Settlement::STATUS_MISSING_CODE] == 2 &&
            x_report[:remainder_breakdown][Settlement::STATUS_UNISSUED_CODE] == 1)
    check('X 合计 21 = 两店旧类 0 原账合计 12+9',
          x_report[:total_quantity] == 21)
  end

  # 日表只说旧类 0 有 9 件：绝不按近一期 S/T 比例摊开；
  # 另有已签旧子类小计 01=4、02=3 时，只公布可推知的子类行与上级余量 2。
  def scenario_daily_total_and_signed_subtotals
    section('场景二：日表类级 9 件 + 已签旧子类小计（禁止比例摊分）')

    daily = Settlement::Partition.new(
      id: 'P-DAILY-1115', namespace: 'east', store: '东店', date: '2026-11-15',
      kind: :daily, rows: [{ ref: 'D-0', old_category: 0, quantity: 9 }]
    )
    signed_subs = Settlement::Partition.new(
      id: 'P-SUB-1115', namespace: 'east', store: '东店', date: '2026-11-15',
      kind: :subtotals, signed: true, approver: '采购主管·王签',
      rows: [
        { ref: 'S-01', old_category: 0, old_subcategory: '01', quantity: 4 },
        { ref: 'S-02', old_category: 0, old_subcategory: '02', quantity: 3 }
      ]
    )
    crosswalk = Settlement::CategoryCrosswalk.new([
      { scope: 'east', old_path: [0], new_path: ['X'] },
      { scope: 'east', old_path: [0, '01'], new_path: ['X', 'A'] },
      { scope: 'east', old_path: [0, '02'], new_path: ['X', 'B'] }
    ])
    tree = Settlement::NewCategoryTree.new(nodes: {
      'X' => { name: '新类 X' },
      'X-A' => { parent: 'X', name: '子类 A' },
      'X-B' => { parent: 'X', name: '子类 B' }
    })

    result = Settlement::LedgerBuilder.new(crosswalk: crosswalk, tree: tree)
                                       .build(partitions: [daily, signed_subs])
    ledger = result.ledger
    lines = ledger.lines

    check('无重叠冲突时构建成功', !result.conflicts?)
    signed_a = lines.find { |line| line.old_path == %w[0 01] }
    signed_b = lines.find { |line| line.old_path == %w[0 02] }
    residual = lines.find { |line| line.status == Settlement::STATUS_RESIDUAL }
    check('已签子类 01 公布为 X/A 4 件（signed）',
          signed_a&.new_path == %w[X A] && signed_a.quantity == 4 &&
            signed_a.status == Settlement::STATUS_SIGNED)
    check('已签子类 02 公布为 X/B 3 件（signed）',
          signed_b&.new_path == %w[X B] && signed_b.quantity == 3 &&
            signed_b.status == Settlement::STATUS_SIGNED)
    check('上级共同自洽余量 = 9-4-3 = 2 件留在 X',
          residual&.new_path == ['X'] && residual.quantity == 2 &&
            residual.basis.include?('parent 9'))
    check('公布行互不重叠且合计仍为 9', lines.sum(&:quantity) == 9)
    check('9 件没有被摊到 S/T 商品（全部无商品维度）',
          lines.none? { |line| line.product || line.grain == Settlement::GRAIN_PRODUCT })

    x_report = ledger.resolution_report.find { |entry| entry[:node] == 'X' }
    check('X 最细确定层级为子类（已签 7 件），余量 2 件在上级',
          x_report[:finest_determined_level] == Settlement::GRAIN_SUBCATEGORY &&
            x_report[:determined_at_subcategory] == 7 &&
            x_report[:unsupported_remainder] == 2)

    # 对照：只有日表 9、没有任何已签子类小计时，9 整件留在类级，不做比例拆分。
    lone = Settlement::LedgerBuilder.new(crosswalk: crosswalk).build(partitions: [daily])
    lone_line = lone.ledger.lines
    check('无子类小计时仅一条类级 9 件行',
          lone_line.size == 1 && lone_line.first.quantity == 9 &&
            lone_line.first.grain == Settlement::GRAIN_CATEGORY &&
            lone_line.first.status == Settlement::STATUS_REPORTED &&
            lone_line.first.new_path == ['X'] && lone_line.first.product.nil?)
    check('无子类小计时同样不产生 S/T 摊分',
          lone.ledger.explicit_table.size == 0)
  end

  # 多表重叠小计会把余量加两次：先给出矛盾分区与可核最小范围，且账本不重复计数。
  def scenario_overlapping_subtotals_conflict
    section('场景三：重叠小计矛盾（矛盾分区 + 最小可核范围 + 不重复加余量）')

    daily = Settlement::Partition.new(
      id: 'P-DAILY-1115', namespace: 'east', store: '东店', date: '2026-11-15',
      kind: :daily, rows: [{ ref: 'D-0', old_category: 0, quantity: 9 }]
    )
    signed_subs = Settlement::Partition.new(
      id: 'P-SUB-1115', namespace: 'east', store: '东店', date: '2026-11-15',
      kind: :subtotals, signed: true,
      rows: [
        { ref: 'S-01', old_category: 0, old_subcategory: '01', quantity: 4 },
        { ref: 'S-02', old_category: 0, old_subcategory: '02', quantity: 3 }
      ]
    )
    # 第 46 周周报归档条把同一份日表类 0 小计又报了一次（覆盖同一原分区）。
    weekly_archive = Settlement::ArchiveEntry.new(
      id: 'ARC-W46-1115', namespace: 'east', date: '2026-11-15',
      title: '第46周周报重叠小计', signed: false,
      participating_partition_ids: ['P-DAILY-1115'],
      lines: [{ old_path: [0], quantity: 9 }]
    )
    crosswalk = Settlement::CategoryCrosswalk.new([
      { scope: 'east', old_path: [0], new_path: ['X'] },
      { scope: 'east', old_path: [0, '01'], new_path: ['X', 'A'] },
      { scope: 'east', old_path: [0, '02'], new_path: ['X', 'B'] }
    ])

    builder = Settlement::LedgerBuilder.new(crosswalk: crosswalk)
    result = builder.build(partitions: [daily, signed_subs], archives: [weekly_archive])

    check('检出 1 组重叠小计矛盾', result.conflict_report.count == 1)
    conflict = result.conflict_report.conflicts.first
    check('矛盾来源同时包含日表分区与周报归档',
          conflict.source_ids.sort == %w[ARC-W46-1115 P-DAILY-1115].sort,
          conflict.source_ids.inspect)

    range = conflict.minimal_range(crosswalk: crosswalk)
    check('可核最小范围的交集分区是 P-DAILY-1115',
          range[:overlapping_partition_ids] == ['P-DAILY-1115'], range.inspect)
    check('最小范围锁定同一时间、同一旧类路径 0 与新类 X',
          range[:time_key] == '2026-11-15' &&
            range[:old_category_path] == ['0'] &&
            range[:new_category_path] == ['X'], range.inspect)
    check('矛盾报告可枚举涉事来源分区与被覆盖的原分区',
          result.conflict_report.partition_ids.include?('P-DAILY-1115') &&
            conflict.conflicting_partition_ids.include?('P-DAILY-1115') &&
            conflict.source_ids.include?('ARC-W46-1115'))

    check('重复的周报小计被隔离（不进入滚算）',
          result.quarantined_fact_ids.size == 1)
    total_published = result.ledger.lines.sum(&:quantity)
    check('隔离后公布行合计仍为 9，余量没有被加两次（否则会是 11 或 4+3+4 类重复）',
          total_published == 9, "total=#{total_published} lines=#{result.ledger.lines.map { |l| [l.status, l.quantity] }.inspect}")
    residual = result.ledger.lines.find { |line| line.status == Settlement::STATUS_RESIDUAL }
    check('余量仍只有一份 2 件', residual&.quantity == 2)

    raised = false
    begin
      builder.build!(partitions: [daily, signed_subs], archives: [weekly_archive])
    rescue Settlement::OverlapConflictError => error
      raised = error.report.count == 1
    end
    check('严格构建 build! 抛出携带矛盾报告的 OverlapConflictError', raised)
  end

  # 恢复老的已核准分类小计：值与参与统计的原分区都来自归档快照，
  # 不碰巧返回当前东西两份表的合计。
  def scenario_archive_provenance_restore
    section('场景四：恢复老小计并指回参与统计的原分区')

    october_archive = Settlement::ArchiveEntry.new(
      id: 'ARC-OCT-CLASS0', namespace: 'monthly', period: '2026-10',
      title: '2026年10月已核准分类小计（旧类0）', approved: true, signed: true,
      approver: '月度核准委员会', archived_at: '2026-11-05',
      participating_partition_ids: %w[P-EAST-OCT P-WEST-OCT],
      contributions: { 'P-EAST-OCT' => 60, 'P-WEST-OCT' => 40 },
      lines: [{ old_path: [0], quantity: 100 }]
    )
    registry = Settlement::ArchiveRegistry.new([october_archive])

    restored = registry.restore('ARC-OCT-CLASS0')
    check('恢复出的已核准旧类 0 小计为归档值 100',
          restored.quantity(path: [0]) == 100)
    check('恢复结果指回当时参与统计的原分区 P-EAST-OCT/P-WEST-OCT',
          restored.participating_partition_ids == %w[P-EAST-OCT P-WEST-OCT])
    check('原分区贡献快照保留 60/40',
          restored.provenance[:contributions] == { 'P-EAST-OCT' => 60, 'P-WEST-OCT' => 40 })

    # 当前（11 月）东西两份表的旧类 0 原始合计：12 + 9 = 21，与 10 月归档无关。
    east_nov = Settlement::Partition.new(
      id: 'P-EAST-NOV', namespace: 'east', store: '东店', period: '2026-11', kind: :detail,
      dictionary: Settlement::CodeDictionary.new(entries: { 5 => { product: 'S' } }),
      rows: [
        { ref: 'E-ROW-1', old_category: 0, short_code: 5, quantity: 10 },
        { ref: 'E-ROW-2', old_category: 0, short_code: nil, quantity: 2 }
      ]
    )
    west_nov = Settlement::Partition.new(
      id: 'P-WEST-NOV', namespace: 'west', store: '西店', period: '2026-11', kind: :detail,
      dictionary: Settlement::CodeDictionary.new(entries: { 5 => { product: 'T' } }),
      rows: [
        { ref: 'W-ROW-1', old_category: 0, short_code: 5, quantity: 8 },
        { ref: 'W-ROW-2', old_category: 0, short_code: 9, quantity: 1 }
      ]
    )
    current_two_table_total = east_nov.class_quantity(0) + west_nov.class_quantity(0)
    check('当前东西两份表旧类 0 合计为 21（不等于归档 100）', current_two_table_total == 21)
    check('恢复老小计不会碰巧返回当前两份合计',
          restored.quantity(path: [0]) != current_two_table_total)
    check('归档证明中的分区是 10 月原分区，不含当前 11 月分区',
          (restored.participating_partition_ids & %w[P-EAST-NOV P-WEST-NOV]).empty?)

    approved_frame = registry.approved_frame
    check('已核准归档小计可输出为 Daru 表并被过滤接口读取',
          approved_frame.is_a?(Daru::DataFrame) &&
            approved_frame[:quantity].to_a.include?(100) &&
            approved_frame.where(approved_frame[:archive_id].eq('ARC-OCT-CLASS0'))[:quantity].to_a == [100])

    missing = false
    begin
      registry.restore('ARC-NO-SUCH')
    rescue Settlement::ArchiveNotFound
      missing = true
    end
    check('未知归档 id 抛出 ArchiveNotFound', missing)
  end

  def final_report
    puts "\n=== 验收结果 ==="
    puts "检查项 #{@checks}，失败 #{@failures}"
    if @failures.zero?
      puts '全部验收通过：东西两店同类 X 不同商品 S/T、9 件不摊分、三态可分、' \
           '子类只公布可推知行、重叠矛盾可定位、归档恢复可溯源、Daru 索引/过滤可读转换记录。'
      exit 0
    else
      puts '存在失败检查，请见上方 ✗ 行。'
      exit 1
    end
  end
end

Acceptance.run
