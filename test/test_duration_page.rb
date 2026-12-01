require 'minitest/autorun'
require 'date'
require 'tmpdir'
require 'fileutils'
require 'spreadsheet'

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'roo-xls'

FILES_DIR = File.join(File.dirname(__dir__), 'test', 'files')

class TestDurationPage < Minitest::Test
  SCENARIO = {
    2 => { raw: 1.25, seconds: 108_000 },
    3 => { raw: -0.25, seconds: -21_600 },
    4 => { raw: 0, seconds: 0 },
    5 => { raw: 0.5, seconds: 43_200 }
  }.freeze

  def open_page(base)
    Roo::Excel.new(File.join(FILES_DIR, "duration_page_#{base}.xls"))
  end

  def test_cumulative_hours_four_values_become_seconds_in_each_base
    %w[1900 1904].each do |base|
      excel = open_page(base)
      sheet = excel.sheets.first

      SCENARIO.each do |row, expectation|
        coordinate = "B#{row} (#{base} base)"
        assert_equal :duration, excel.celltype(row, 2, sheet), coordinate
        assert_equal '[h]:mm:ss', excel.number_format(row, 2, sheet), coordinate
        assert_equal expectation[:seconds], excel.cell(row, 2, sheet), coordinate
        assert_equal expectation[:raw].to_f, excel.raw_value(row, 2, sheet).to_f, coordinate
      end
    end
  end

  def test_zero_and_negative_entries_are_durations_not_numbers
    excel = open_page('1900')
    assert_equal 0, excel.cell(4, 'B')
    assert_equal :duration, excel.celltype(4, 'B')
    assert_equal -21_600, excel.cell(3, 'B')
    assert_equal :duration, excel.celltype(3, 'B')
  end

  def test_half_serial_is_clock_time_in_clock_format_and_float_in_general
    %w[1900 1904].each do |base|
      excel = open_page(base)
      sheet = excel.sheets.first

      assert_equal 'hh:mm:ss', excel.number_format(6, 2, sheet)
      assert_equal :time, excel.celltype(6, 2, sheet)
      assert_equal 12 * 3600, excel.cell(6, 2, sheet) # 12:00:00 since midnight

      assert_equal 'GENERAL', excel.number_format(7, 2, sheet)
      assert_equal :float, excel.celltype(7, 2, sheet)
      assert_kind_of Float, excel.cell(7, 2, sheet)
      assert_equal 0.5, excel.cell(7, 2, sheet)
    end
  end

  def test_cached_formula_cell_matches_direct_cumulative_number
    %w[1900 1904].each do |base|
      excel = open_page(base)
      sheet = excel.sheets.first

      assert_equal '[h]:mm:ss', excel.number_format(8, 2, sheet)
      assert_equal :duration, excel.celltype(8, 2, sheet)
      assert_equal 43_200, excel.cell(8, 2, sheet)
      assert_equal 0.5, excel.raw_value(8, 2, sheet).to_f

      assert_equal excel.cell(5, 2, sheet), excel.cell(8, 2, sheet)
      assert_equal excel.celltype(5, 2, sheet), excel.celltype(8, 2, sheet)
      assert_equal excel.number_format(5, 2, sheet), excel.number_format(8, 2, sheet)
    end
  end

  def test_quoted_bracket_h_is_literal_not_cumulative
    excel = open_page('1900')

    literal_format = excel.number_format(9, 2)
    assert_equal '0"[h]"', literal_format
    refute Roo::Xls::NumberFormat.cumulative_duration?(literal_format)
    assert_equal :float, excel.celltype(9, 2)
    assert_equal 1.25, excel.cell(9, 2)

    mixed_format = excel.number_format(10, 2)
    assert_equal '"[h]":mm:ss', mixed_format
    refute Roo::Xls::NumberFormat.cumulative_duration?(mixed_format)
    assert_equal :time, excel.celltype(10, 2)
    assert_equal 43_200, excel.cell(10, 2)
  end

  def test_formula_without_cached_value_is_marked_missing
    %w[1900 1904].each do |base|
      excel = open_page(base)
      sheet = excel.sheets.first

      assert_equal '[h]:mm:ss', excel.number_format(11, 2, sheet)
      assert_nil excel.cell(11, 2, sheet)
      assert_equal :formula, excel.celltype(11, 2, sheet)
      assert_equal :formula_without_cached_value, excel.missing_reason(11, 2, sheet)
    end
  end

  def test_large_serial_duration_is_base_independent_but_real_date_follows_base
    durations = %w[1900 1904].to_h do |base|
      excel = open_page(base)
      [base, excel.cell(13, 2)]
    end
    assert_equal 3_456_000_000, durations['1900'] # 40000 * 86400
    assert_equal durations['1900'], durations['1904']

    date_1900 = open_page('1900').cell(14, 2)
    date_1904 = open_page('1904').cell(14, 2)
    assert_equal Date.new(2009, 7, 6), date_1900
    assert_equal Date.new(2013, 7, 7), date_1904
    assert_equal :date, open_page('1900').celltype(14, 2)
    refute_equal date_1900, date_1904
  end

  def test_format_analyzer_distinguishes_cumulative_tokens_from_literals
    assert Roo::Xls::NumberFormat.cumulative_duration?('[h]:mm:ss')
    assert Roo::Xls::NumberFormat.cumulative_duration?('[hh]:mm:ss')
    assert Roo::Xls::NumberFormat.cumulative_duration?('[h]:mm')
    assert Roo::Xls::NumberFormat.cumulative_duration?('[m]:ss')
    assert Roo::Xls::NumberFormat.cumulative_duration?('[s]')
    assert Roo::Xls::NumberFormat.cumulative_duration?('[$-409][h]:mm:ss')
    assert Roo::Xls::NumberFormat.cumulative_duration?('[Red][H]:MM:SS')

    refute Roo::Xls::NumberFormat.cumulative_duration?('0"[h]"')
    refute Roo::Xls::NumberFormat.cumulative_duration?('"[h]"')
    refute Roo::Xls::NumberFormat.cumulative_duration?('"[h]":mm:ss')
    refute Roo::Xls::NumberFormat.cumulative_duration?('hh:mm:ss')
    refute Roo::Xls::NumberFormat.cumulative_duration?('yyyy-mm-dd')
    refute Roo::Xls::NumberFormat.cumulative_duration?('General')

    assert Roo::Xls::NumberFormat.date_or_time?('hh:mm:ss')
    assert Roo::Xls::NumberFormat.date_or_time?('[h]:mm:ss')
    assert Roo::Xls::NumberFormat.date_or_time?('yyyy-mm-dd')
    refute Roo::Xls::NumberFormat.date_or_time?('0"[h]"')
    refute Roo::Xls::NumberFormat.date_or_time?('"[h]"')
    refute Roo::Xls::NumberFormat.date_or_time?('General')
  end

  def test_generated_workbook_round_trip_covers_same_contract
    Dir.mktmpdir do |dir|
      path = File.join(dir, 'generated_duration.xls')
      book = Spreadsheet::Workbook.new
      sheet = book.create_worksheet(name: 'Sheet1')
      duration_format = Spreadsheet::Format.new(number_format: '[h]:mm:ss')

      { 0 => 1.25, 1 => -0.25, 2 => 0, 3 => 0.5 }.each do |row_index, value|
        sheet.row(row_index)[0] = value
        sheet.row(row_index).set_format(0, duration_format)
      end

      formula = Spreadsheet::Formula.new
      formula.value = 0.5
      formula.data = "\x1f" + [0.5].pack('d')
      sheet.row(4)[0] = formula
      sheet.row(4).set_format(0, duration_format)

      missing_formula = Spreadsheet::Formula.new
      missing_formula.value = nil
      sheet.row(5)[0] = missing_formula
      sheet.row(5).set_format(0, duration_format)

      book.write(path)

      excel = Roo::Excel.new(path)
      assert_equal 108_000, excel.cell(1, 1)
      assert_equal -21_600, excel.cell(2, 1)
      assert_equal 0, excel.cell(3, 1)
      assert_equal 43_200, excel.cell(4, 1)
      assert_equal :duration, excel.celltype(1, 1)
      assert_equal 43_200, excel.cell(5, 1)
      assert_equal :duration, excel.celltype(5, 1)
      assert_nil excel.cell(6, 1)
      assert_equal :formula, excel.celltype(6, 1)
      assert_equal :formula_without_cached_value, excel.missing_reason(6, 1)
    end
  end

  def test_exported_csv_renders_cumulative_time_without_raising
    require 'csv'
    excel = open_page('1900')
    rows = CSV.parse(excel.to_csv)

    assert_equal ['项目', '原始序数'], rows[0]
    assert_equal ['累计工时 30:00:00（序数 1.25）', '30:00:00'], rows[1]
    assert_equal ['冲减工时 -06:00:00（序数 -0.25）', '-6:00:00'], rows[2]
    assert_equal ['零工时（序数 0）', '00:00:00'], rows[3]
    assert_equal ['累计工时 12:00:00（序数 0.5）', '12:00:00'], rows[4]
    assert_equal ['上岗钟点 12:00（序数 0.5，普通钟点格式）', '12:00:00'], rows[5]
    assert_equal ['数量格 0.5（无时间格式）', '0.5'], rows[6]
    assert_equal ['公式复制累计值（带缓存 0.5，=B5）', '12:00:00'], rows[7]
  end

  def test_yaml_and_xml_export_handle_duration_type
    excel = open_page('1900')
    yaml = excel.to_yaml
    assert_includes yaml, 'celltype: duration'
    assert_includes yaml, 'value: 108000'

    xml = excel.to_xml
    assert_includes xml, 'type="duration"'
    assert_includes xml, '>108000<'
  end

  def test_legacy_number_and_date_reports_are_unchanged
    numbers = Roo::Excel.new(File.join(FILES_DIR, 'numbers1.xls'))
    assert_equal 10, numbers.a4
    assert_equal 11, numbers.b4

    base_1900 = Roo::Excel.new(File.join(FILES_DIR, '1900_base.xls'))
    assert_equal Date.new(2009, 6, 15), base_1900.cell(1, 1)
    assert_equal :date, base_1900.celltype(1, 1)

    base_1904 = Roo::Excel.new(File.join(FILES_DIR, '1904_base.xls'))
    assert_equal Date.new(2009, 6, 15), base_1904.cell(1, 1)
    assert_equal :date, base_1904.celltype(1, 1)

    time_test = Roo::Excel.new(File.join(FILES_DIR, 'time-test.xls'))
    assert_equal 12 * 3600 + 13 * 60 + 14, time_test.cell('B', 1)
    assert_equal :time, time_test.celltype('B', 1)
  end
end
