require 'roo/xls/version'
require 'roo/xls/number_format'
require 'roo/base'
require 'spreadsheet'
require 'tmpdir'

module Roo
  # Class for handling Excel-Spreadsheets
  class Excel < Roo::Base
    FORMULAS_MESSAGE = 'the spreadsheet gem does not support formulas, so roo can not.'
    CHARGUESS =
      begin
        require 'charguess'
        true
      rescue LoadError
        false
      end

    attr_reader :workbook

    # Creates a new Excel spreadsheet object.
    # Parameter packed: :zip - File is a zip-file
    def initialize(filename, options = {})
      packed = options[:packed]
      file_warning = options[:file_warning] || :error
      mode = options[:mode] || 'rb+'

      if is_stream?(filename)
        @workbook = ::Spreadsheet.open(filename, mode)
      else
        file_type_check(filename, '.xls', 'an Excel', file_warning, packed)
        Dir.mktmpdir do |tmpdir|
          filename = download_uri(filename, tmpdir) if uri?(filename)
          if filename.is_a?(::String) && filename[0, 7] == 'stream:'
            filename = open_from_stream(filename[7..-1], tmpdir)
          end
          filename = unzip(filename, tmpdir) if packed == :zip

          @filename = filename
          unless File.file?(@filename)
            raise IOError, "file #{@filename} does not exist"
          end
          @workbook = ::Spreadsheet.open(filename, mode)
        end
      end

      super(filename, options)
      @formula = {}
      @fonts = {}
      @cell_format = {}
      @cell_raw = {}
      @cell_missing = {}
    end

    def worksheets
      @worksheets ||= workbook.worksheets
    end

    def encoding=(codepage)
      @workbook.encoding = codepage
    end

    # returns an array of sheet names in the spreadsheet
    def sheets
      @sheets ||= worksheets.collect { |worksheet| normalize_string(worksheet.name) }
    end

    # this method lets you find the worksheet with the most data
    def longest_sheet
      sheet(worksheets.inject do |m, o|
        o.row_count > m.row_count ? o : m
      end.name)
    end

    # returns the content of a cell. The upper left corner is (1,1) or ('A',1)
    def cell(row, col, sheet = default_sheet)
      validate_sheet!(sheet)

      read_cells(sheet)
      raise 'should be read' unless @cells_read[sheet]
      row, col = normalize(row, col)
      if celltype(row, col, sheet) == :date
        yyyy, mm, dd = @cell[sheet][[row, col]].split('-')
        return Date.new(yyyy.to_i, mm.to_i, dd.to_i)
      end
      if celltype(row, col, sheet) == :string
        platform_specific_encoding(@cell[sheet][[row, col]])
      else
        @cell[sheet] && @cell[sheet][[row, col]]
      end
    end

    # returns the type of a cell:
    # * :float
    # * :string,
    # * :date
    # * :percentage
    # * :formula
    # * :time
    # * :duration (accumulated elapsed time, value in signed seconds)
    # * :datetime
    def celltype(row, col, sheet = default_sheet)
      read_cells(sheet)
      row, col = normalize(row, col)
      begin
        if @formula[sheet] && @formula[sheet][[row, col]]
          :formula
        elsif @cell_type[sheet]
          @cell_type[sheet][[row, col]]
        end
      rescue
        puts "Error in sheet #{sheet}, row #{row}, col #{col}"
        raise
      end
    end

    # returns NO formula in excel spreadsheets
    def formula(_row, _col, _sheet = nil)
      raise NotImplementedError, FORMULAS_MESSAGE
    end
    alias_method :formula?, :formula

    # Returns the original Excel number-format string stored for a cell,
    # for example `[h]:mm:ss` or `0"[h]"`.
    def number_format(row, col, sheet = default_sheet)
      validate_sheet!(sheet)
      read_cells(sheet)
      row, col = normalize(row, col)
      @cell_format[sheet] && @cell_format[sheet][[row, col]]
    end

    # Returns the original numeric serial behind a cell. For a formula
    # cell this is the cached result; it is nil when the formula carries
    # no cached value.
    def raw_value(row, col, sheet = default_sheet)
      validate_sheet!(sheet)
      read_cells(sheet)
      row, col = normalize(row, col)
      @cell_raw[sheet] && @cell_raw[sheet][[row, col]]
    end

    # Returns a machine-readable reason when a cell cannot provide its
    # value from the file, for example
    # `:formula_without_cached_value`; nil for readable cells.
    def missing_reason(row, col, sheet = default_sheet)
      validate_sheet!(sheet)
      read_cells(sheet)
      row, col = normalize(row, col)
      @cell_missing[sheet] && @cell_missing[sheet][[row, col]]
    end

    # CSV presentation for accumulated durations reuses the time formatter:
    # the signed second count renders as a cumulative HH:MM:SS string
    # (108000 -> "30:00:00"), matching the `[h]:mm:ss` display.
    def cell_to_csv(row, col, sheet)
      if celltype(row, col, sheet) == :duration
        integer_to_timestring(cell(row, col, sheet))
      else
        super
      end
    end

    # returns NO formulas in excel spreadsheets
    def formulas(_sheet = nil)
      raise NotImplementedError, FORMULAS_MESSAGE
    end

    # Given a cell, return the cell's font
    def font(row, col, sheet = default_sheet)
      read_cells(sheet)
      row, col = normalize(row, col)
      @fonts[sheet][[row, col]]
    end

    # shows the internal representation of all cells
    # mainly for debugging purposes
    def to_s(sheet = default_sheet)
      read_cells(sheet)
      @cell[sheet].inspect
    end

    private

    # converts name of a sheet to index (0,1,2,..)
    def sheet_no(name)
      return name - 1 if name.is_a?(Integer)
      i = 0
      worksheets.each do |worksheet|
        return i if name == normalize_string(worksheet.name)
        i += 1
      end
      raise StandardError, "sheet '#{name}' not found"
    end

    def normalize_string(value)
      value = every_second_null?(value) ? remove_every_second_null(value) : value
      if CHARGUESS && (encoding = CharGuess.guess(value))
        encoding.encode Encoding::UTF_8
      else
        platform_specific_encoding(value)
      end
    end

    def platform_specific_encoding(value)
      result =
        case RUBY_PLATFORM.downcase
        when /darwin|solaris/
          value.encode Encoding::UTF_8
        when /mswin32/
          value.encode Encoding::ISO_8859_1
        else
          value
        end
      result = remove_every_second_null(result) if every_second_null?(result)
      result
    end

    def every_second_null?(str)
      result = true
      return false if str.length < 2
      0.upto(str.length / 2 - 1) do |i|
        if str[i * 2 + 1, 1] != "\000"
          result = false
          break
        end
      end
      result
    end

    def remove_every_second_null(str)
      result = ''
      0.upto(str.length / 2 - 1) do |i|
        c = str[i * 2, 1]
        result += c
      end
      result
    end

    # helper function to set the internal representation of cells
    def set_cell_values(sheet, row, col, i, v, value_type, formula, _tr, font,
                        format_string = nil, raw_value = nil)
      # key = "#{y},#{x+i}"
      key = [row, col + i]
      @cell_type[sheet] = {} unless @cell_type[sheet]
      @cell_type[sheet][key] = value_type
      @formula[sheet] = {} unless @formula[sheet]
      @formula[sheet][key] = formula if formula
      @cell[sheet] = {} unless @cell[sheet]
      @fonts[sheet] = {} unless @fonts[sheet]
      @fonts[sheet][key] = font
      @cell_format[sheet] = {} unless @cell_format[sheet]
      @cell_format[sheet][key] = format_string if format_string
      @cell_raw[sheet] = {} unless @cell_raw[sheet]
      @cell_raw[sheet][key] = raw_value unless raw_value.nil?

      @cell[sheet][key] =
        case value_type
        when :float
          v.to_f
        when :string
          v
        when :date
          v
        when :datetime
          @cell[sheet][key] = DateTime.new(v.year, v.month, v.day, v.hour, v.min, v.sec)
        when :percentage
          v.to_f
        when :time
          v
        else
          v
        end
    end

    # ruby-spreadsheet has a font object so we're extending it
    # with our own functionality but still providing full access
    # to the user for other font information
    module ExcelFontExtensions
      def bold?(*_args)
        # From ruby-spreadsheet doc: 100 <= weight <= 1000, bold => 700, normal => 400
        weight == 700
      end

      def italic?
        italic
      end

      def underline?
        underline != :none
      end
    end

    # read all cells in the selected sheet
    def read_cells(sheet = default_sheet)
      validate_sheet!(sheet)
      return if @cells_read[sheet]

      worksheet = @workbook.worksheet(sheet_no(sheet))
      row_index = 1
      worksheet.each(0) do |row|
        (0..row.size).each do |cell_index|
          cell = row.at(cell_index)
          next if cell.nil? # skip empty cells

          format = row.format(cell_index)
          format_string = format&.number_format.to_s
          col_index = cell_index + 1
          key = [row_index, col_index]

          duration =
            if Roo::Xls::NumberFormat.cumulative_duration?(format_string)
              read_cell_duration(row, cell_index)
            end

          if duration
            value_type, value, raw_value, missing_reason = duration
          elsif cell.class == ::Spreadsheet::Formula && cell.value.nil?
            next # skip empty formula cells
          elsif date_or_time?(row, cell_index, format)
            value_type, value = read_cell_date_or_time(row, cell_index)
            raw_value = read_cell_content(row, cell_index)
            missing_reason = nil
          else
            value_type, value = read_cell(row, cell_index)
            raw_value = read_cell_content(row, cell_index)
            missing_reason = nil
          end

          formula = tr = nil # TODO:???
          font = format.font
          font.extend(ExcelFontExtensions)
          set_cell_values(sheet, row_index, col_index, 0, value, value_type, formula, tr, font,
                          format_string, raw_value)
          if missing_reason
            @cell_missing[sheet] ||= {}
            @cell_missing[sheet][key] = missing_reason
          end
        end # row
        row_index += 1
      end # worksheet
      @cells_read[sheet] = true
    end

    # Get the contents of a cell, accounting for the
    # way formula stores the value
    def read_cell_content(row, idx)
      cell = row.at(idx)
      cell = row[idx] if row[idx].class == ::Spreadsheet::Link
      cell = cell.value if cell.class == ::Spreadsheet::Formula
      cell
    end

    # Test the cell to see if it's a valid date/time.
    def date_or_time?(row, idx, format = row.format(idx))
      if Roo::Xls::NumberFormat.date_or_time?(format.number_format)
        cell = read_cell_content(row, idx)
        true if (Float(cell, exception: false) || 0) > 0
      else
        false
      end
    end

    # Read a cell whose format expresses an accumulated elapsed duration
    # (for example `[h]:mm:ss`, where serial 1.25 renders as 30:00:00).
    # The serial counts days, so the duration in seconds is the raw value
    # times 86400. Unlike a clock time it may exceed 24 hours, be zero or
    # negative, and it does not shift with the workbook's 1900/1904 base.
    # Returns [cell_type, seconds, raw_serial, missing_reason].
    def read_cell_duration(row, idx)
      raw_cell = row.at(idx)
      cached_value = read_cell_content(row, idx)
      if cached_value.nil?
        if raw_cell.is_a?(::Spreadsheet::Formula)
          return [:formula, nil, nil, :formula_without_cached_value]
        end
        return [:duration, 0, 0.0, nil]
      end

      raw_number = Float(cached_value, exception: false)
      if raw_number.nil?
        return [:string, cached_value.to_s, cached_value, nil]
      end

      seconds = (raw_number * Roo::Xls::NumberFormat::SECONDS_PER_DAY).round
      [:duration, seconds, raw_number, nil]
    end

    # Read the date-time cell and convert to,
    # the date-time values for Roo
    def read_cell_date_or_time(row, idx)
      cell = read_cell_content(row, idx)
      cell = cell.to_s.to_f
      if cell < 1.0
        value_type = :time
        f = cell * 24.0 * 60.0 * 60.0
        secs = f.round
        h = (secs / 3600.0).floor
        secs -= 3600 * h
        m = (secs / 60.0).floor
        secs -= 60 * m
        s = secs
        value = h * 3600 + m * 60 + s
      else
        datetime =
          if row.at(idx).class == ::Spreadsheet::Formula
            if row.respond_to?(:set_datetime, true)
              # 1.3.4+
              row.send(:set_datetime, cell)
            else
              # 1.3.3-
              row.send(:_datetime, cell)
            end
          else
            row.datetime(idx)
          end
        if datetime.hour != 0 ||
           datetime.min != 0 ||
           datetime.sec != 0
          value_type = :datetime
          value = datetime
        else
          value_type = :date
          value =
            if row.at(idx).class == ::Spreadsheet::Formula
              if row.respond_to?(:set_date, true)
                # 1.3.4+
                row.send(:set_date, cell)
              else
                # 1.3.3-
                row.send(:_date, cell)
              end
            else
              row.date(idx)
            end
          value = sprintf('%04d-%02d-%02d', value.year, value.month, value.day)
        end
      end
      [value_type, value]
    end

    # Read the cell and based on the class,
    # return the values for Roo
    def read_cell(row, idx)
      cell = read_cell_content(row, idx)
      case cell
      when Float, Integer
        value_type = :float
        value = cell.to_f
      when ::Spreadsheet::Link
        value_type = :link
        value = cell
      when String, TrueClass, FalseClass
        value_type = :string
        value = cell.to_s
      else
        value_type = cell.class.to_s.downcase.to_sym
        value = nil
      end # case
      [value_type, value]
    end
  end
end
