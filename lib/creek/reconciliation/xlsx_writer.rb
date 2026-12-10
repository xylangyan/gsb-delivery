# frozen_string_literal: true

require 'zip'
require 'fileutils'
require 'date'

module Creek
  module Reconciliation
    # Minimal dependency-free XLSX writer used for the reconciliation volume.
    # It emits explicit numeric/date/text cells (never drops a literal zero),
    # a shared-string table and the small style set the volume needs. The
    # output is readable again by Creek (and Excel).
    class XlsxWriter
      Cell = Struct.new(:value, :style, keyword_init: true)

      STYLE_ORDER = %i[
        default header integer date time text wrap bold_wrap warning hold
      ].freeze

      STYLE_XF = {
        default: { num_fmt_id: 0, font: 0, fill: 0, wrap: false },
        header: { num_fmt_id: 0, font: 1, fill: 2, wrap: true, center: true },
        integer: { num_fmt_id: 1, font: 0, fill: 0, wrap: false },
        date: { num_fmt_id: 14, font: 0, fill: 0, wrap: false },
        time: { num_fmt_id: 20, font: 0, fill: 0, wrap: false },
        text: { num_fmt_id: 49, font: 0, fill: 0, wrap: false },
        wrap: { num_fmt_id: 0, font: 0, fill: 0, wrap: true },
        bold_wrap: { num_fmt_id: 0, font: 1, fill: 0, wrap: true },
        warning: { num_fmt_id: 0, font: 2, fill: 0, wrap: true },
        hold: { num_fmt_id: 0, font: 1, fill: 3, wrap: true }
      }.freeze

      class SheetSpec
        attr_reader :name, :rows, :freeze_header, :column_widths

        def initialize(name, freeze_header: true)
          @name = name
          @rows = []
          @freeze_header = freeze_header
          @column_widths = {}
        end

        def add_row(values)
          @rows << values
        end

        def width_for(column_index, length)
          current = @column_widths[column_index] || 0
          @column_widths[column_index] = [current, length].max
        end
      end

      def self.cell(value, style = :default)
        Cell.new(value: value, style: style)
      end

      def initialize(path)
        @path = path
        @sheets = []
        @shared_strings = []
        @shared_index = {}
      end

      def add_sheet(name, freeze_header: true)
        spec = SheetSpec.new(sanitize_name(name), freeze_header: freeze_header)
        @sheets << spec
        spec
      end

      def write
        directory = File.dirname(File.expand_path(@path))
        FileUtils.mkdir_p(directory) unless Dir.exist?(directory)

        sheet_xmls = @sheets.each_with_index.map { |sheet, index| sheet_xml(sheet, index + 1) }

        Zip::OutputStream.open(@path) do |zip|
          zip.put_next_entry('[Content_Types].xml')
          zip.write(content_types_xml)
          zip.put_next_entry('_rels/.rels')
          zip.write(root_rels_xml)
          zip.put_next_entry('xl/workbook.xml')
          zip.write(workbook_xml)
          zip.put_next_entry('xl/_rels/workbook.xml.rels')
          zip.write(workbook_rels_xml)
          zip.put_next_entry('xl/styles.xml')
          zip.write(styles_xml)
          zip.put_next_entry('xl/sharedStrings.xml')
          zip.write(shared_strings_xml)
          sheet_xmls.each_with_index do |xml, index|
            zip.put_next_entry("xl/worksheets/sheet#{index + 1}.xml")
            zip.write(xml)
          end
        end
        @path
      end

      private

      def sanitize_name(name)
        cleaned = name.to_s.gsub(%r{[\\/\?\*\[\]:]}, ' ')
        cleaned = cleaned[0, 31] || 'Sheet'
        cleaned.empty? ? 'Sheet' : cleaned
      end

      def escape_xml(text)
        text.to_s
            .gsub('&', '&amp;')
            .gsub('<', '&lt;')
            .gsub('>', '&gt;')
            .gsub('"', '&quot;')
            .gsub("'", '&apos;')
      end

      def shared_index(text)
        key = text.to_s
        return @shared_index[key] if @shared_index.key?(key)

        index = @shared_strings.size
        @shared_strings << key
        @shared_index[key] = index
        index
      end

      def content_types_xml
        overrides = @sheets.each_with_index.map do |_sheet, index|
          "<Override PartName=\"/xl/worksheets/sheet#{index + 1}.xml\" " \
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
            <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
            <Default Extension="xml" ContentType="application/xml"/>
            <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
            <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
            <Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
            #{overrides}
          </Types>
        XML
      end

      def root_rels_xml
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
          </Relationships>
        XML
      end

      def workbook_xml
        sheets = @sheets.each_with_index.map do |sheet, index|
          "<sheet name=\"#{escape_xml(sheet.name)}\" sheetId=\"#{index + 1}\" r:id=\"rId#{index + 1}\"/>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
                    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
            <workbookPr/>
            <sheets>#{sheets}</sheets>
          </workbook>
        XML
      end

      def workbook_rels_xml
        relationships = @sheets.each_with_index.map do |_sheet, index|
          id = index + 1
          "<Relationship Id=\"rId#{id}\" Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet\" Target=\"worksheets/sheet#{id}.xml\"/>"
        end.join
        relationships += '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        relationships += '<Relationship Id="rIdSharedStrings" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            #{relationships}
          </Relationships>
        XML
      end

      def styles_xml
        xfs = STYLE_ORDER.each_with_index.map do |key, index|
          spec = STYLE_XF[key]
          alignment = if spec[:wrap] || spec[:center]
                        align_attrs = +' vertical="top"'
                        align_attrs << ' horizontal="center"' if spec[:center]
                        align_attrs << ' wrapText="1"' if spec[:wrap]
                        "<alignment#{align_attrs}/>"
                      end
          apply = +''
          apply << ' applyNumberFormat="1"' if spec[:num_fmt_id] != 0
          apply << ' applyFont="1"' if spec[:font] != 0
          apply << ' applyFill="1"' if spec[:fill] != 0
          apply << ' applyAlignment="1"' if alignment
          "<xf numFmtId=\"#{spec[:num_fmt_id]}\" fontId=\"#{spec[:font]}\" fillId=\"#{spec[:fill]}\" borderId=\"0\"#{apply}>" \
            "#{alignment}</xf>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
            <fonts count="3">
              <font><sz val="11"/><name val="PingFang SC"/></font>
              <font><b/><sz val="11"/><color rgb="FF1F3864"/><name val="PingFang SC"/></font>
              <font><b/><sz val="11"/><color rgb="FFC00000"/><name val="PingFang SC"/></font>
            </fonts>
            <fills count="4">
              <fill><patternFill patternType="none"/></fill>
              <fill><patternFill patternType="gray125"/></fill>
              <fill><patternFill patternType="solid"><fgColor rgb="FFD9E1F2"/><bgColor indexed="64"/></patternFill></fill>
              <fill><patternFill patternType="solid"><fgColor rgb="FFFFF2CC"/><bgColor indexed="64"/></patternFill></fill>
            </fills>
            <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
            <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
            <cellXfs count="#{STYLE_ORDER.size}">#{xfs}</cellXfs>
            <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
          </styleSheet>
        XML
      end

      def shared_strings_xml
        entries = @shared_strings.map do |text|
          "<si><t xml:space=\"preserve\">#{escape_xml(text)}</t></si>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
               count="#{@shared_strings.size}" uniqueCount="#{@shared_strings.size}">#{entries}</sst>
        XML
      end

      def sheet_xml(sheet, _index)
        rows_xml = sheet.rows.each_with_index.map do |row, row_index|
          row_number = row_index + 1
          cells_xml = row.each_with_index.map do |value, column_index|
            write_cell(value, column_index, row_number, sheet)
          end.compact.join
          "<row r=\"#{row_number}\">#{cells_xml}</row>"
        end.join

        cols_xml = build_cols(sheet)
        pane_xml =
          if sheet.freeze_header && !sheet.rows.empty?
            '<sheetViews><sheetView workbookViewId="0">' \
              '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>' \
              '</sheetView></sheetViews>'
          else
            '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
          end

        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
                     xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
            #{pane_xml}
            <sheetFormatPr defaultRowHeight="15"/>
            #{cols_xml}
            <sheetData>#{rows_xml}</sheetData>
            <pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>
          </worksheet>
        XML
      end

      def build_cols(sheet)
        return '' if sheet.column_widths.empty?

        cols = sheet.column_widths.sort_by { |index, _| index }.map do |index, length|
          width = [[length * 1.7 + 2, 9].max, 60].min
          "<col min=\"#{index + 1}\" max=\"#{index + 1}\" width=\"#{width.to_i}\" customWidth=\"1\"/>"
        end.join
        "<cols>#{cols}</cols>"
      end

      def write_cell(value, column_index, row_number, sheet)
        column_letter = CellRef.index_to_letters(column_index + 1)
        ref = "#{column_letter}#{row_number}"

        if value.is_a?(Cell)
          style_key = value.style
          raw = value.value
        else
          style_key = :default
          raw = value
        end

        style_index = STYLE_ORDER.index(style_key) || 0
        record_width(sheet, column_index, raw)

        return nil if raw.nil?

        case raw
        when true, false
          "<c r=\"#{ref}\" s=\"#{style_index}\" t=\"b\"><v>#{raw ? 1 : 0}</v></c>"
        when Date
          serial = (raw - Date.new(1899, 12, 30)).to_i
          cell_style = style_key == :default ? STYLE_ORDER.index(:date) : style_index
          "<c r=\"#{ref}\" s=\"#{cell_style}\"><v>#{serial}</v></c>"
        when Time
          seconds = raw.hour * 3600 + raw.min * 60 + raw.sec
          serial = format('%.6f', seconds / 86_400.0)
          cell_style = style_key == :default ? STYLE_ORDER.index(:time) : style_index
          "<c r=\"#{ref}\" s=\"#{cell_style}\"><v>#{serial}</v></c>"
        when Integer
          "<c r=\"#{ref}\" s=\"#{style_index}\"><v>#{raw}</v></c>"
        when Float
          text = raw == raw.to_i ? raw.to_i.to_s : raw.to_s
          "<c r=\"#{ref}\" s=\"#{style_index}\"><v>#{text}</v></c>"
        else
          index = shared_index(raw.to_s)
          "<c r=\"#{ref}\" s=\"#{style_index}\" t=\"s\"><v>#{index}</v></c>"
        end
      end

      def record_width(sheet, column_index, value)
        text =
          case value
          when Date then value.iso8601
          when Time then value.strftime('%H:%M:%S')
          when nil then ''
          else value.to_s
          end
        length = text.each_char.sum { |char| char.each_byte.any? { |byte| byte > 127 } ? 2 : 1 }
        sheet.width_for(column_index, length)
      end
    end
  end
end
