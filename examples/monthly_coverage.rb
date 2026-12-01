#!/usr/bin/env ruby
# frozen_string_literal: true

# Demonstrates the museum loan-period monthly coverage table built on
# EDTF::Interval#monthly_report.
#
#   ruby examples/monthly_coverage.rb
#
# The query window is the bounded February-March 2024 window; the same
# window is used for all three registered records.

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))

require 'edtf'

WINDOW = '2024-02/2024-03'

RECORDS = [
  ['记录一：借展开始只标月，结束精确到日', '2024-02/2024-03-02'],
  ['记录二：明确开放末端（..）', '2024-02/..'],
  ['记录三：末端未知（空端）', '2024-02/']
].freeze

def print_record(title, literal, window)
  interval = EDTF.parse!(literal)
  report = interval.monthly_report(window)

  puts '=' * 78
  puts "#{title}"
  puts "EDTF 原记: #{literal}"
  puts "查询窗: #{report.start_date.iso8601} .. #{report.end_date.iso8601} (#{window})"
  boundary = ->(date) { date ? date.iso8601 : 'nil（未写定）' }
  puts format('起止原字面: 起=%-10p 采用月初边界=%s | 止=%-12p 采用日尾边界=%s',
              report.start_literal, boundary.call(report.start_boundary),
              report.end_literal, boundary.call(report.end_boundary))
  puts '-' * 78

  report.entries.each do |row|
    span = row.first_day ? "#{row.first_day.iso8601} .. #{row.last_day.iso8601}" : '-'
    puts format('  %s  确知覆盖 %2d 天  (%s)  [%s]',
                row.month_literal, row.days, span, row.status)

    if row.pending_range
      puts format('      └ 待核范围: %s .. %s（%d 天），末端原字面为 %p，不凭空造日',
                  row.pending_range.begin.iso8601, row.pending_range.end.iso8601,
                  row.pending_days, row.end_literal)
    end
  end

  puts "  确知天数合计: #{report.total_days}"
  if report.pending_range
    puts "  待核范围合计: #{report.pending_range.begin.iso8601} .. #{report.pending_range.end.iso8601}"
  end
  puts
end

RECORDS.each { |title, literal| print_record(title, literal, WINDOW) }
