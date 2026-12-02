#!/usr/bin/env ruby
# frozen_string_literal: true

# 诊断验证入口：
#   ruby diagnostics/run_diagnostic.rb
#
# 在 SQLite 样本上完整复现补货批次外键事故，自动给出：
#   - 出事源单与最小冲突源单集合（甲+丙）
#   - 实际归并写入的表与触发器候选值
#   - 批末第一个拒绝的约束（fk_summary_rewrite_origin_assoc）
#   - SQL 未发出 / 触发器候选 / 真正提交 三态证据
#   - 原对账库与读者账面保全证据
#   - 保存点内仓行预检用例、甲乙真实提交边界延迟用例
#   - 甲乙联合受理计划与真正交库的行级等价校验
# 全部内置检查通过时退出码 0，否则 1；JSON 证据写入 diagnostics/tmp/run/evidence_report.json。

require_relative 'evidence_collector'

include GsbBatchDiagnostic

def line(char = '─', width = 78)
  puts char * width
end

def section(title)
  puts
  puts "■ #{title}"
  line
end

def kv(label, value)
  puts format('  %-28s %s', "#{label}:", value)
end

def render_report(evidence)
  r = evidence.report
  env = r['environment']
  seed = r['seed']
  canon = r['canonical_full_batch']
  diag = r['diagnosis']
  preserve = r['preservation']
  probe = r['savepoint_precheck_probe']
  plan = r['joint_acceptance_plan']

  puts '=' * 78
  puts 'GSB1109-PERSONAL-43903 补货批次外键冲突 · Sequel + SQLite 诊断验证'
  puts '=' * 78
  kv('生成时间', r['generated_at'])
  kv('Ruby', "#{env['ruby']} (#{env['ruby_platform']})")
  kv('Sequel', env['sequel'])
  kv('sqlite3 gem / 库', "#{env['sqlite3_gem']} / SQLite #{env['sqlite_library']}")
  kv('工作目录', r['paths']['work_dir'])
  kv('原始对账库(种子)', r['paths']['seed_reconcile_db'])

  section('1. 现有样本：缓存规则 + 可正常读的基准账本')
  kv('缓存规则条数', seed['cached_rules_count'].to_s)
  kv('基准账本行数', seed['baseline_ledger_count'].to_s)
  kv('基线仓行', seed['shelf_count'].to_s)
  kv('种子逻辑校验和', seed['checksum_before'][0, 24])
  puts '  缓存规则: RULE-SHELF-COORD(v3) / RULE-SUMMARY-ORIGIN(v4) /'
  puts '            RULE-QTY-POSITIVE(v2) / RULE-BASELINE-READ(v1)'
  puts '  基准账本: BL-001/BL-002 汇总 SUM-X@SH-ORIG(100+40)，BL-003 SUM-BASE-K(7)'

  section('2. 整批复现：与真实导入相同的源单顺序 + 外层提交规则')
  kv('源单顺序', 'SRC-JIA(甲) → SRC-YI(乙) → SRC-BING(丙) → SRC-DING(丁)')
  kv('外层规则', '单 Sequel 外层事务；PRAGMA foreign_keys=ON；事务内 ' \
               'PRAGMA defer_foreign_keys=ON；每源单一个保存点；COMMIT=交库边界')
  phase_label = {
    'commit_boundary' => '批末 COMMIT 边界外键拒绝',
    'commit_boundary_constraint' => '批末 COMMIT 边界约束拒绝',
    'precheck_rejected' => '保存点/预检阶段拦截（写 SQL 未发出）',
    'committed' => '已提交'
  }.fetch(canon['phase'], canon['phase'].to_s)
  kv('结果', canon['committed'] ? '已提交（不应出现）' : "批末失败：#{phase_label}")
  kv('异常', "#{canon['error_class']}: #{canon['error_message']}")
  kv('底层异常', canon['wrapped_class'].to_s)
  kv('实际执行源单', canon['applied_doc_nos'].join(', '))
  kv('批末边界约束(按探针顺序)', canon['boundary_constraints'].join(' , '))

  section('3. 诊断结论（自动指出）')
  puts '  【出事源单 / 最小冲突源单】'
  diag['offending_source_docs_minimal_pair'].each do |d|
    puts "    - #{d['label']}组 #{d['doc_no']}  ← 反查得到的最小冲突对"
  end
  kv('最小冲突集合', diag['minimal_sets'].inspect)
  kv('单约束纯净重放集合(去掉无关丁也成立)', diag['exact_single_constraint_sets'].inspect)
  puts '  【批末先拒绝的约束】'
  puts "    ★ #{diag['first_rejected_constraint_at_batch_end']}"
  target_finding = diag['pair_replay']['target_finding'] || canon['findings'].first
  if target_finding
    kv('  违例坐标', target_finding['coordinate'])
    kv('  约束语义', GsbBatchDiagnostic::CONSTRAINT_REGISTRY[diag['target_constraint']]&.dig(:story))
  end
  puts '  【实际归并写入了哪些表】（应用层 SQL 追踪 + 事务内触发器候选快照）'
  wt = diag['tables_actually_written_or_merged']
  trace_ins = wt['trace_insert_statements']
  cand_rows = wt['candidate_rows_inside_tx']
  write_order = %w[source_doc shelf inventory_movement stock_summary
                   summary_rewrite summary_origin_binding trigger_candidate_event]
  write_order.each do |table|
    trace_n = trace_ins[table] || 0
    candidate_n = cand_rows[table] || 0
    next if trace_n.zero? && candidate_n.zero?

    source = if trace_n.positive?
               "应用层发出 INSERT #{trace_n} 条"
             else
               '应用日志无外层 INSERT（写入由库存表触发器在库内完成）'
             end
    puts format('    - %-28s %s；事务内该表可见 %d 行（候选值，未提交）',
               table, source, candidate_n)
  end
  puts "    说明: #{wt['note']}"

  section('4. 子集回放矩阵（同一顺序过滤、同一外层提交规则、各自副本）')
  puts format('  %-34s %-9s %s', '源单子集', '结果', '批末边界约束')
  line('-', 78)
  r['subset_sweep'].each do |key, info|
    status = info['committed'] ? '接受' : '外键失败'
    cons = info['boundary_constraints']
    cons = cons.map { |c| c.sub('fk_', '') }.join(', ')
    puts format('  %-34s %-9s %s', key, status, cons.empty? ? '-' : cons)
  end

  section('5. 三态区分：SQL 未发出 / 触发器候选值 / 真正提交')
  t3 = r['three_state_evidence']
  ns = t3['sql_not_sent_zero_qty']
  puts '  [SQL 没发出去] 零数量探针 SRC-PROBE-ZEROQTY 被缓存规则 RULE-QTY-POSITIVE 拦截：'
  kv('    阶段', ns['phase'].to_s)
  kv('    写语句计数', ns['insert_counts'].to_h.inspect)
  puts "    拦截发现: #{ns['findings'].first}"
  obs = t3['trigger_candidates_inside_tx']
  puts '  [触发器已产生候选值] 整批事务未提交时，同一连接可见：'
  kv('    连接内库存行 / 候选事件', "#{obs[:runner_movements]} / #{obs[:runner_candidate_events]}")
  puts '  [结果真正提交 / 读者不可见未提交候选] 提交前另开读者连接：'
  kv('    读者看到 source_doc / inventory / 候选事件',
     "#{obs[:watcher_source_docs]} / #{obs[:watcher_movements]} / #{obs[:watcher_candidate_events]}")
  sx = obs[:watcher_summary_x]
  kv('    读者仍可读基准账本', "#{obs[:watcher_baseline_ledger]} 行；" \
                           "SUM-X 仍为 #{sx&.[](:shelf_code)}@#{sx&.[](:total_qty)}")
  pc = t3['committed_visible_to_new_reader']['reader_counts']
  puts '  [真正提交] 甲乙联合计划 COMMIT 后，新连接读到：'
  kv('    inventory_movement / stock_summary',
     "#{pc['inventory_movement']} 行 / #{pc['stock_summary']} 行")

  section('6. 出错保全：原对账库与相关读者的可见账面')
  kv('种子校验和(运行前)', preserve['seed_checksum_before'][0, 24])
  kv('种子校验和(全部重放后)', preserve['seed_checksum_after'][0, 24])
  kv('原对账库未被改动', preserve['seed_unchanged'] ? '是 ✓' : '否 ✗')
  kv('失败批次副本回滚后校验和', preserve['failed_replay_checksum'][0, 24])
  kv('副本回滚后与种子一致', preserve['failed_replay_matches_seed'] ? '是 ✓（无半截提交）' : '否 ✗')

  section('7. 能指到仓行的用例')
  puts '  [正常保存点内预检] 探针 SRC-PROBE-SHELF 引用不存在仓行 SH-GHOST：'
  kv('    保存点结果', probe['rolled_back'] ? '发现缺失并回滚到保存点 ✓' : '未回滚 ✗')
  puts "    发现坐标: #{probe['findings'].first}"
  kv('    保存点内已产生候选', "库存候选 #{probe['candidate_movements_inside_savepoint']} 行 / " \
                           "触发器事件 #{probe['candidate_events_inside_savepoint']} 条（随保存点回滚）")
  kv('    新读者连接最终可见探针行', "#{probe['rows_visible_to_fresh_reader_after']} 行")
  puts '  [真实到提交边界的延迟场景] 甲单写 → fk_inventory_movement_shelf 指 SH-YI（乙提供）；'
  puts '    乙单写 → 指 SH-JIA（甲提供）；甲乙同事务合写 → 提交成功（见矩阵 SRC-JIA+SRC-YI=接受）。'

  section('8. 受理计划修正：甲乙联合受理 vs 真正交库')
  kv('受理单元', plan['unit_docs'].join(' + '))
  kv('计划提交', plan['plan_committed'] ? '成功 ✓' : '失败 ✗')
  kv('独立交库参考', plan['reference_committed'] ? '成功 ✓' : '失败 ✗')
  puts '  六张表行级一致性（计划副本 vs 独立交库副本）：'
  plan['plan_vs_reference_table_equality'].each { |t, ok| puts "    #{ok ? '✓' : '✗'} #{t}" }
  puts '  与手工黄金账一致性（汇总/库存/改写/原始关联）：'
  plan['plan_vs_golden_equality'].each { |t, ok| puts "    #{ok ? '✓' : '✗'} #{t}" }
  puts '  计划提交后的汇总行（stock_summary）：'
  plan['plan_summary_rows'].each { |row| puts "    #{row.inspect}" }

  section('9. 内置验证检查')
  passed = evidence.checks.count(&:ok)
  evidence.checks.each do |c|
    puts format('  %s %-52s %s', c.ok ? '[PASS]' : '[FAIL]', c.name, c.ok ? '' : "→ #{c.detail}")
  end
  line
  puts "  合计 #{passed}/#{evidence.checks.size} 项通过；all_checks_passed=#{r['all_checks_passed']}"
  puts
  puts "  JSON 证据: #{r['paths']['evidence_json']}"
  puts '  同事最小冲突重放: ruby diagnostics/replay_minimal_conflict.rb'
  puts '  完整 minitest 用例: ruby diagnostics/test/batch_diagnostic_spec.rb'
  puts '=' * 78
end

def main
  collector = GsbBatchDiagnostic::EvidenceCollector.new
  evidence = collector.collect
  report_dir = File.dirname(evidence.report['paths']['evidence_json'])
  FileUtils.mkdir_p(report_dir)
  File.write(evidence.report['paths']['evidence_json'],
             JSON.pretty_generate(evidence.report))
  render_report(evidence)
  exit(evidence.checks.all?(&:ok) ? 0 : 1)
rescue => e
  warn "诊断运行失败: #{e.class}: #{e.message}"
  warn e.backtrace.first(12).join("\n")
  exit 2
end

main if __FILE__ == $PROGRAM_NAME
