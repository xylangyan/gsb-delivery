#!/usr/bin/env ruby
# frozen_string_literal: true

# 同事重放入口：
#   ruby diagnostics/replay_minimal_conflict.rb
#
# 只重放反查出的最小冲突源单 甲(SRC-JIA)+丙(SRC-BING)，
# 使用与真实导入完全相同的源单相对顺序（甲→丙）和外层提交规则
# （单外层事务 + defer_foreign_keys + 逐单保存点 + COMMIT 边界校验）。
# 预期得到同一类失败：批末 Sequel::ForeignKeyConstraintViolation，
# 边界探针点名 fk_summary_rewrite_origin_assoc（SUM-X 的链式改写）。
# 脚本退出码 0 表示“证据按预期复现”；若指纹不符则退出 1。

require_relative 'batch_diagnostic'
require 'json'
require 'fileutils'

include GsbBatchDiagnostic

work_dir = File.join(DEFAULT_TMP_DIR, 'colleague')
FileUtils.rm_rf(work_dir)
FileUtils.mkdir_p(File.join(work_dir, 'replays'))

session = DiagnosisSession.new(work_dir: work_dir)
result = session.replay(MINIMAL_CONFLICT_PAIR, name: 'colleague_jiabing')
pair_target = result.boundary_findings.find { |f| f.constraint == TARGET_CONSTRAINT }

puts '=' * 72
puts '最小冲突源单重放证据（同事版）'
puts '=' * 72
puts "源单顺序(与实际导入一致): #{result.docs.map { |d| "#{d['label']}##{d['doc_no']}" }.join(' → ')}"
puts '外层提交规则: 单 Sequel 外层事务; PRAGMA foreign_keys=ON;'
puts '              PRAGMA defer_foreign_keys=ON; 每源单保存点; COMMIT 即交库边界'
puts
puts "复现结果: #{result.committed ? '意外提交成功' : "批末失败 (#{result.phase})"}"
puts "异常类型: #{result.error_class}"
puts "异常信息: #{result.error_message}"
puts
puts '批末边界外键违例（PRAGMA foreign_key_check + 约束注册表映射）:'
result.boundary_findings.each_with_index do |f, i|
  star = f.constraint == TARGET_CONSTRAINT ? ' ★ 与整批事故同因' : ''
  puts "  #{i + 1}. #{f.constraint}#{star}"
  puts "     坐标: #{f.coordinate}"
  puts "     语义: #{CONSTRAINT_REGISTRY[f.constraint]&.dig(:story) || f.detail}"
end
puts
if pair_target
  puts '结论: 甲+丙 两单即可复现同一类批末外键失败——'
  puts "      甲先把汇总 SUM-X 从原有关联 SH-ORIG 改写为 SH-JIA；"
  puts '      丙随后把同一汇总编号再改写为 SH-BING，改写前关联 SH-JIA'
  puts '      不在 summary_origin_binding 的原有外键关联内，'
  puts "      #{TARGET_CONSTRAINT} 在 COMMIT 边界首先（在整批中为唯一）拒绝。"
  puts '      丁(SRC-DING) 与本证据无任何表/键交集，加入与否不改变该指纹。'
else
  puts '结论: 未复现目标约束指纹，请检查样本/版本。'
end

evidence = {
  'replay' => 'minimal_conflict_pair',
  'doc_nos' => MINIMAL_CONFLICT_PAIR,
  'order' => result.docs.map { |d| d['doc_no'] },
  'committed' => result.committed,
  'phase' => result.phase,
  'error_class' => result.error_class,
  'error_message' => result.error_message,
  'boundary_constraints' => result.boundary_constraints,
  'target_constraint' => TARGET_CONSTRAINT,
  'target_finding' => pair_target ? {
    constraint: pair_target.constraint, coordinate: pair_target.coordinate,
    shelf_code: pair_target.shelf_code, detail: pair_target.detail
  } : nil,
  'reader_counts_after_rollback' => result.reader_snapshot.transform_values(&:size),
  'db_path' => result.path
}
evidence_path = File.join(work_dir, 'colleague_evidence.json')
File.write(evidence_path, JSON.pretty_generate(evidence))
puts
puts "证据 JSON: #{evidence_path}"
puts "样本库副本(可自行用 sqlite3/Sequel 打开): #{result.path}"
puts '=' * 72

reproduced = !result.committed &&
             result.error_class == 'Sequel::ForeignKeyConstraintViolation' &&
             result.target_hit? && !pair_target.nil?
exit(reproduced ? 0 : 1)
