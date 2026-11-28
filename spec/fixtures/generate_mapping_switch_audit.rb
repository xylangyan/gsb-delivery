# frozen_string_literal: true

# Builds test/files/mapping_switch_audit.xlsx, a hand-crafted workbook used by
# the mapping switch audit specs. The package is written directly instead of
# going through a spreadsheet application so that formula cells without cached
# values and truly blank / absent cells can be represented exactly.
require "fileutils"
require "roo"
require "roo/utils"
require "zip"

TARGET = File.expand_path("../../test/files/mapping_switch_audit.xlsx", __dir__)

CONTENT_TYPES = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
    <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
    <Default Extension="xml" ContentType="application/xml"/>
    <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
    <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
    <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
    <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
    <Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
  </Types>
XML

ROOT_RELS = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
    <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
  </Relationships>
XML

WORKBOOK = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
    <sheets>
      <sheet name="North" sheetId="1" r:id="rId1"/>
      <sheet name="South" sheetId="2" r:id="rId2"/>
    </sheets>
  </workbook>
XML

WORKBOOK_RELS = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
    <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
    <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
    <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
    <Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>
  </Relationships>
XML

# Style 0 is General; style 1 uses a custom "000" number format so numeric
# values render with leading zeros (7 => "007").
STYLES = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
    <numFmts count="1">
      <numFmt numFmtId="164" formatCode="000"/>
    </numFmts>
    <cellXfs count="2">
      <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
      <xf numFmtId="164" fontId="0" fillId="0" borderId="0" applyNumberFormat="1"/>
    </cellXfs>
  </styleSheet>
XML

SHARED_STRINGS = %w[unit item main backup_old backup_new].freeze

SHARED_STRINGS_XML = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="#{SHARED_STRINGS.count}" uniqueCount="#{SHARED_STRINGS.count}">
    #{SHARED_STRINGS.map.with_index { |s, i| "<si><t>#{s}</t></si>" }.join}
  </sst>
XML

def header_row
  cells = SHARED_STRINGS.each_with_index.map do |_, index|
    col = Roo::Utils.number_to_letter(index + 1)
    %(<c r="#{col}1" t="s"><v>#{index}</v></c>)
  end
  %(<row r="1">#{cells.join}</row>)
end

def text_cell(ref, text)
  %(<c r="#{ref}" t="inlineStr"><is><t>#{text}</t></is></c>)
end

def number_cell(ref, raw)
  %(<c r="#{ref}" s="1"><v>#{raw}</v></c>)
end

def blank_cell(ref)
  %(<c r="#{ref}"/>)
end

def uncached_formula_cell(ref, formula)
  %(<c r="#{ref}" s="1"><f>#{formula}</f></c>)
end

def cached_formula_cell(ref, formula, cached_raw)
  %(<c r="#{ref}" s="1"><f>#{formula}</f><v>#{cached_raw}</v></c>)
end

NORTH_SHEET = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
    <dimension ref="A1:E13"/>
    <sheetData>
      #{header_row}
      <row r="2">#{text_cell("A2", "U1")}#{text_cell("B2", "P")}#{number_cell("C2", "7")}</row>
      <row r="3">#{text_cell("A3", "U1")}#{text_cell("B3", "Q")}#{uncached_formula_cell("C3", "1+7")}#{number_cell("D3", "10")}</row>
      <row r="4">#{text_cell("A4", "U1")}#{text_cell("B4", "R")}#{uncached_formula_cell("C4", "4+5")}</row>
      <row r="5">#{text_cell("A5", "U1")}#{text_cell("B5", "S")}#{blank_cell("C5")}#{number_cell("D5", "10")}#{number_cell("E5", "9")}</row>
      <row r="6">#{text_cell("A6", "U2")}#{text_cell("B6", "T")}#{number_cell("C6", "8")}</row>
      <row r="7">#{text_cell("A7", "U3")}#{text_cell("B7", "V")}#{number_cell("C7", "11")}</row>
      <row r="8">#{text_cell("A8", "U4")}#{text_cell("B8", "X")}#{uncached_formula_cell("C8", "1+2")}</row>
      <row r="9">#{text_cell("A9", "U5")}#{text_cell("B9", "Y")}#{text_cell("C9", "AB1")}</row>
      <row r="10">#{text_cell("A10", "U6")}#{text_cell("B10", "W")}#{blank_cell("C10")}#{number_cell("E10", "13")}</row>
      <row r="11">#{text_cell("A11", "U7")}#{text_cell("B11", "Z")}#{number_cell("E11", "14")}</row>
      <row r="12">#{text_cell("A12", "U8")}#{text_cell("B12", "AA")}#{cached_formula_cell("C12", "1+1", "2")}</row>
      <row r="13">#{text_cell("A13", "U8")}#{text_cell("B13", "AB")}#{number_cell("C13", "2")}</row>
    </sheetData>
  </worksheet>
XML

SOUTH_SHEET = <<~XML.freeze
  <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
  <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
    <dimension ref="A1:E3"/>
    <sheetData>
      #{header_row}
      <row r="2">#{text_cell("A2", "U1")}#{text_cell("B2", "S")}#{blank_cell("C2")}#{number_cell("D2", "10")}#{number_cell("E2", "9")}</row>
      <row r="3">#{text_cell("A3", "U3")}#{text_cell("B3", "V")}#{number_cell("C3", "12")}</row>
    </sheetData>
  </worksheet>
XML

FileUtils.mkdir_p(File.dirname(TARGET))
File.delete(TARGET) if File.exist?(TARGET)

Zip::File.open(TARGET, create: true) do |zip|
  zip.get_output_stream("[Content_Types].xml") { |stream| stream.write(CONTENT_TYPES) }
  zip.get_output_stream("_rels/.rels") { |stream| stream.write(ROOT_RELS) }
  zip.get_output_stream("xl/workbook.xml") { |stream| stream.write(WORKBOOK) }
  zip.get_output_stream("xl/_rels/workbook.xml.rels") { |stream| stream.write(WORKBOOK_RELS) }
  zip.get_output_stream("xl/styles.xml") { |stream| stream.write(STYLES) }
  zip.get_output_stream("xl/sharedStrings.xml") { |stream| stream.write(SHARED_STRINGS_XML) }
  zip.get_output_stream("xl/worksheets/sheet1.xml") { |stream| stream.write(NORTH_SHEET) }
  zip.get_output_stream("xl/worksheets/sheet2.xml") { |stream| stream.write(SOUTH_SHEET) }
end

puts "wrote #{TARGET}"
