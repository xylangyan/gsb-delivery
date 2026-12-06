#!/usr/bin/env ruby
# frozen_string_literal: true

# 题面小样的双解析路径回验脚本（可离线直接运行）：
#   ruby review/sample/verify_paths.rb
#
# 用 review/sample/configs.rb 中的 A/B/C 三个核准配置分别实际读取 original.csv：
#   - Ruby 路径：SmarterCSV 纯 Ruby 解析器（acceleration: false）
#   - 原生路径：SmarterCSV 的 C 扩展解析器（acceleration: true，缺失时自动本地编译）
# 然后逐配置比对“原件行号 × 原列名”的事实矩阵（absent/nil/string/numeric + 值 + Ruby 类型）。
# 两条路径必须完全一致，否则以非零状态退出。

$LOAD_PATH.unshift(File.expand_path('../../lib', __dir__))

require 'gsb_review'

case_dir = File.dirname(File.expand_path(__FILE__))
case_ = GsbReview::CaseLoader.load(case_dir)

GsbReview::NativePath.ensure_available!
ruby_runs = GsbReview::Runner.read_case(case_, path: :ruby)
native_runs = GsbReview::Runner.read_case(case_, path: :native)

matrix = lambda do |runs|
  runs.map do |run|
    [run.config_id, run.facts.sort.map { |(row, field), fact| [[row, field], fact.to_h] }]
  end
end

puts "案件: #{case_.name}（#{case_dir}）"
puts "原生 C 扩展: #{GsbReview::NativePath.available? ? '已加载' : '不可用'}"
ruby_runs.each do |run|
  puts "  配置 #{run.config_id}: #{run.row_count} 行 × #{case_.fields.size} 列（Ruby 路径）"
end
native_runs.each do |run|
  puts "  配置 #{run.config_id}: #{run.row_count} 行 × #{case_.fields.size} 列（原生 C 路径）"
end

if matrix.call(ruby_runs) == matrix.call(native_runs)
  puts 'VERIFY OK: Ruby 路径与原生 C 路径的事实矩阵（行号/列/状态/值/类型）完全一致。'
  exit 0
else
  warn 'VERIFY FAILED: Ruby 路径与原生 C 路径的事实矩阵不一致。'
  exit 1
end
