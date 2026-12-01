# Generates the duty-roster duration page used by test/test_duration_page.rb.
#
# Two classic XLS workbooks are written from the same layout:
#   duration_page_1900.xls - workbook date base 1899-12-31 (Excel 1900 system)
#   duration_page_1904.xls - workbook date base 1904-01-01 (Excel 1904 system)
#
# The spreadsheet gem writer always emits the 1900 DATEMODE record, so the
# 1904 edition is produced by flipping the DATEMODE flag (record 0x0022)
# in the generated binary. The patch is verified by re-reading the workbook.
#
# Run with the task bundle, e.g.:
#   ruby test/files/build_duration_page.rb

require 'spreadsheet'
require 'date'
require 'fileutils'

FILES_DIR = __dir__
DURATION_FORMAT = '[h]:mm:ss'
CLOCK_FORMAT = 'hh:mm:ss'
LITERAL_H_FORMAT = '0"[h]"'
LITERAL_H_CLOCK_FORMAT = '"[h]":mm:ss'
DATE_FORMAT = 'yyyy-mm-dd'
LARGE_SERIAL = 40_000

# Labels: [writer_row, writer_col, text]. Writer coordinates are 0-based;
# Roo coordinates are one-based (Roo row = writer row + 1).
LABELS = [
  [0, 0, '项目'],
  [0, 1, '原始序数'],
  [1, 0, '累计工时 30:00:00（序数 1.25）'],
  [2, 0, '冲减工时 -06:00:00（序数 -0.25）'],
  [3, 0, '零工时（序数 0）'],
  [4, 0, '累计工时 12:00:00（序数 0.5）'],
  [5, 0, '上岗钟点 12:00（序数 0.5，普通钟点格式）'],
  [6, 0, '数量格 0.5（无时间格式）'],
  [7, 0, '公式复制累计值（带缓存 0.5，=B5）'],
  [8, 0, '格式里引号圈住的 [h] 是字样（0"[h]"，序数 1.25）'],
  [9, 0, '引号 [h] 加钟点码（"[h]":mm:ss，序数 0.5）'],
  [10, 0, '公式没有缓存值（累计小时格式）'],
  [12, 0, "同一较大序数 #{LARGE_SERIAL} 的累计时长（不随基准移动）"],
  [13, 0, "同一较大序数 #{LARGE_SERIAL} 的交班日期（按本册基准）"]
].freeze

# Values: [writer_row, writer_col, value, format_string_or_nil].
VALUES = [
  [1, 1, 1.25, DURATION_FORMAT],
  [2, 1, -0.25, DURATION_FORMAT],
  [3, 1, 0, DURATION_FORMAT],
  [4, 1, 0.5, DURATION_FORMAT],
  [5, 1, 0.5, CLOCK_FORMAT],
  [6, 1, 0.5, nil],
  [8, 1, 1.25, LITERAL_H_FORMAT],
  [9, 1, 0.5, LITERAL_H_CLOCK_FORMAT],
  [12, 1, LARGE_SERIAL, DURATION_FORMAT],
  [13, 1, LARGE_SERIAL, DATE_FORMAT]
].freeze

def put_cell(sheet, row_index, col_index, value, format_string = nil)
  row = sheet.row(row_index)
  row[col_index] = value
  if format_string
    row.set_format(col_index, Spreadsheet::Format.new(number_format: format_string))
  end
end

def cached_formula(cached_value, formula_tokens)
  formula = Spreadsheet::Formula.new
  formula.value = cached_value
  formula.data = formula_tokens
  formula
end

def build_workbook
  book = Spreadsheet::Workbook.new
  sheet = book.create_worksheet(name: 'Duration')

  LABELS.each do |row_index, col_index, text|
    put_cell(sheet, row_index, col_index, text)
  end
  VALUES.each do |row_index, col_index, value, format|
    put_cell(sheet, row_index, col_index, value, format)
  end

  # =B5: ptgRef (0x24) referencing writer row 4 / column 1 (Roo cell B5),
  # carrying the cached cumulative value 0.5.
  formula_ref_b5 = "\x24" + [4, 1].pack('v2')
  put_cell(sheet, 7, 1, cached_formula(0.5, formula_ref_b5), DURATION_FORMAT)

  # A formula (=0) whose cached result is absent: the writer emits the
  # empty-result marker, so readers see Formula#value == nil.
  formula_without_cache = "\x1f" + [0.0].pack('d')
  put_cell(sheet, 10, 1, cached_formula(nil, formula_without_cache), DURATION_FORMAT)

  book
end

def verify_base(path, expected)
  workbook = Spreadsheet.open(path)
  actual = workbook.date_base
  raise "date base mismatch for #{path}: #{actual} != #{expected}" unless
    actual.year == expected.year && actual.month == expected.month && actual.day == expected.day
  puts "wrote #{File.basename(path)} (date base #{actual.strftime('%Y-%m-%d')})"
end

path_1900 = File.join(FILES_DIR, 'duration_page_1900.xls')
path_1904 = File.join(FILES_DIR, 'duration_page_1904.xls')

build_workbook.write(path_1900)
verify_base(path_1900, DateTime.new(1899, 12, 31))

FileUtils.cp(path_1900, path_1904)
data = File.binread(path_1904)
datemode_record = "\x22\x00\x02\x00\x00\x00" # opcode 0x0022, length 2, flag 0
positions = []
offset = 0
while (position = data.index(datemode_record, offset))
  positions << position
  offset = position + 1
end
unless positions.size == 1
  raise "expected exactly one DATEMODE record in #{path_1904}, found #{positions.size}"
end
data.setbyte(positions.first + 4, 1)
File.binwrite(path_1904, data)
verify_base(path_1904, DateTime.new(1904, 1, 1))
