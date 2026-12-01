#!/usr/bin/env ruby
# Prints the ingestion result for the duty-roster duration page:
# original number format, original numeric serial, Roo classification and
# the value handed to the receiving end (seconds for cumulative durations).
#
#   ruby examples/duration_report.rb

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'roo-xls'
require 'date'

FILES_DIR = File.expand_path('../test/files', __dir__)

# [Roo row, column, description] for the scenario cells of the page.
SCENARIO_CELLS = [
  [2, 'B', '累计 1.25（屏幕 30:00:00）'],
  [3, 'B', '冲减 -0.25（-06:00:00）'],
  [4, 'B', '零小时 0'],
  [5, 'B', '累计 0.5（12:00:00）'],
  [6, 'B', '普通钟点格 0.5（当天 12 点）'],
  [7, 'B', '无时间格式数量格 0.5'],
  [8, 'B', '带缓存的公式格（复制 0.5）'],
  [9, 'B', '引号圈住 [h] 的字样格式'],
  [10, 'B', '引号 [h] 加普通钟点码'],
  [11, 'B', '无缓存值的公式格'],
  [13, 'B', '较大序数 40000 的累计时长'],
  [14, 'B', '较大序数 40000 的真日期']
].freeze

def display_value(excel, row, col)
  value = excel.cell(row, col)
  case value
  when Date, DateTime
    value.to_s
  when nil
    '—（缺资料）'
  else
    value.inspect
  end
end

def report(base)
  path = File.join(FILES_DIR, "duration_page_#{base}.xls")
  excel = Roo::Excel.new(path)
  sheet = excel.sheets.first
  base_year = excel.workbook.date_base.year
  puts "== duration_page_#{base}.xls | 日期基准 #{base_year} 年 | 工作表 #{sheet} =="
  header = format('%-4s %-34s %-18s %-16s %-10s %s',
                  '单元格', '场景', '原格式', '原数字', '归类', '入库值 / 备注')
  puts header
  puts '-' * header.length
  SCENARIO_CELLS.each do |row, col, description|
    coordinate = "#{col}#{row}"
    format_string = excel.number_format(row, col, sheet).to_s
    raw = excel.raw_value(row, col, sheet)
    raw_text = raw.nil? ? '—' : raw.inspect
    type = excel.celltype(row, col, sheet).to_s
    note =
      if (reason = excel.missing_reason(row, col, sheet))
        "缺少缓存值（#{reason}）"
      else
        display_value(excel, row, col)
      end
    puts format('%-4s %-34s %-18s %-16s %-10s %s',
                coordinate, description, format_string, raw_text, type, note)
  end
  puts
end

report('1900')
report('1904')
