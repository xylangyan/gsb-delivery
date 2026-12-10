# frozen_string_literal: true

require 'zip'
require 'fileutils'
require 'json'

# Builds the GSB1109-PERSONAL-62448 inventory reconciliation scenario as real
# OOXML archives and CSV registers. The same builder backs the RSpec scenarios
# and the runnable example under examples/gsb1109_inventory.
module GsbScenario
  module RawXlsx
    class Book
      MAIN_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
      REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
      PACKAGE_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'

      def initialize(date1904: false)
        @date1904 = date1904
        @parts = {}
        @workbook_sheets = []
        @rels = []
        @shared = []
        @shared_index = {}
        @styles = default_styles
      end

      def styles(xfs:, num_fmts: [])
        @styles = { xfs: xfs, num_fmts: num_fmts }
      end

      # sheets: [{name:, sheet_id:, rid:, target:, cells: {ref => spec}}]
      # spec: {text: String} shared string | {v: String, t: 'n'|nil, s: index}
      #       | {style_only: true, s: index}
      def add_sheet(name:, sheet_id:, rid:, target:, cells:)
        @workbook_sheets << { name: name, sheet_id: sheet_id, rid: rid }
        @rels << { id: rid, target: target }
        @parts[target] = sheet_xml(cells)
      end

      # Registers a worksheet relationship/content entry whose XML part is not
      # written (simulates a temporarily inaccessible registered sheet).
      def add_missing_sheet(name:, sheet_id:, rid:, target:)
        @workbook_sheets << { name: name, sheet_id: sheet_id, rid: rid }
        @rels << { id: rid, target: target }
        @missing_targets ||= []
        @missing_targets << target
      end

      def write(path)
        FileUtils.mkdir_p(File.dirname(path))
        Zip::OutputStream.open(path) do |zip|
          zip.put_next_entry('[Content_Types].xml')
          zip.write(content_types)
          zip.put_next_entry('_rels/.rels')
          zip.write(root_rels)
          zip.put_next_entry('xl/workbook.xml')
          zip.write(workbook_xml)
          zip.put_next_entry('xl/_rels/workbook.xml.rels')
          zip.write(workbook_rels)
          zip.put_next_entry('xl/styles.xml')
          zip.write(styles_xml)
          zip.put_next_entry('xl/sharedStrings.xml')
          zip.write(shared_strings_xml)
          @parts.each do |target, xml|
            entry = target.start_with?('xl/') ? target : "xl/#{target}"
            zip.put_next_entry(entry)
            zip.write(xml)
          end
        end
        path
      end

      private

      def default_styles
        {
          num_fmts: [[164, 'yyyy"年"m"月"d"日"']],
          xfs: [
            { num_fmt_id: 0 },   # 0 General (ordinary numbers)
            { num_fmt_id: 1 },   # 1 integer
            { num_fmt_id: 14 },  # 2 built-in date m/d/yyyy
            { num_fmt_id: 20 },  # 3 h:mm time
            { num_fmt_id: 49 },  # 4 text @
            { num_fmt_id: 164 }  # 5 custom Chinese date on an empty cell
          ]
        }
      end

      def esc(text)
        text.to_s.gsub('&', '&amp;').gsub('<', '&lt;').gsub('>', '&gt;')
            .gsub('"', '&quot;')
      end

      def shared_index(text)
        key = text.to_s
        return @shared_index[key] if @shared_index.key?(key)

        index = @shared.size
        @shared << key
        @shared_index[key] = index
        index
      end

      def sheet_xml(cells)
        rows = cells.keys.group_by { |ref| ref.match(/\d+$/)[0].to_i }.sort
        row_xml = rows.map do |row_number, refs|
          cell_xml = refs.sort_by { |ref| ref =~ /[A-Z]+/ ? ref[/[A-Z]+/] : '' }.map do |ref|
            cell_spec_xml(ref, cells[ref])
          end.join
          "<row r=\"#{row_number}\">#{cell_xml}</row>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <worksheet xmlns="#{MAIN_NS}" xmlns:r="#{REL_NS}">
            <sheetViews><sheetView workbookViewId="0"/></sheetViews>
            <sheetFormatPr defaultRowHeight="15"/>
            <sheetData>#{row_xml}</sheetData>
            <pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>
          </worksheet>
        XML
      end

      def cell_spec_xml(ref, spec)
        style = " s=\"#{spec[:s]}\"" if spec[:s]
        if spec[:style_only]
          return "<c r=\"#{ref}\"#{style}/>"
        end

        if spec.key?(:text)
          index = shared_index(spec[:text])
          "<c r=\"#{ref}\"#{style} t=\"s\"><v>#{index}</v></c>"
        elsif spec[:t] == 'inlineStr'
          "<c r=\"#{ref}\"#{style} t=\"inlineStr\"><is><t xml:space=\"preserve\">#{esc(spec[:v])}</t></is></c>"
        else
          type = spec[:t] ? " t=\"#{spec[:t]}\"" : ''
          "<c r=\"#{ref}\"#{style}#{type}><v>#{esc(spec[:v])}</v></c>"
        end
      end

      def content_types
        sheet_overrides = (@parts.keys + (@missing_targets || [])).map do |target|
          part = target.start_with?('xl/') ? target : "/xl/#{target}"
          "<Override PartName=\"#{part}\" ContentType=\"application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml\"/>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
            <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
            <Default Extension="xml" ContentType="application/xml"/>
            <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
            <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
            <Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
            #{sheet_overrides}
          </Types>
        XML
      end

      def root_rels
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <Relationships xmlns="#{PACKAGE_REL}">
            <Relationship Id="rId1" Type="#{REL_NS}/officeDocument" Target="xl/workbook.xml"/>
          </Relationships>
        XML
      end

      def workbook_xml
        date_flag = @date1904 ? ' date1904="1"' : ''
        sheets = @workbook_sheets.map do |sheet|
          "<sheet name=\"#{esc(sheet[:name])}\" sheetId=\"#{sheet[:sheet_id]}\" r:id=\"#{sheet[:rid]}\"/>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <workbook xmlns="#{MAIN_NS}" xmlns:r="#{REL_NS}">
            <workbookPr#{date_flag}/>
            <sheets>#{sheets}</sheets>
          </workbook>
        XML
      end

      def workbook_rels
        relationships = @rels.map do |rel|
          target = rel[:target]
          "<Relationship Id=\"#{rel[:id]}\" Type=\"#{REL_NS}/worksheet\" Target=\"#{target}\"/>"
        end.join
        relationships += "<Relationship Id=\"rIdStyles\" Type=\"#{REL_NS}/styles\" Target=\"styles.xml\"/>"
        relationships += "<Relationship Id=\"rIdSharedStrings\" Type=\"#{REL_NS}/sharedStrings\" Target=\"sharedStrings.xml\"/>"
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <Relationships xmlns="#{PACKAGE_REL}">#{relationships}</Relationships>
        XML
      end

      def styles_xml
        num_fmts = @styles[:num_fmts].map do |id, code|
          "<numFmt numFmtId=\"#{id}\" formatCode=\"#{esc(code)}\"/>"
        end.join
        xfs = @styles[:xfs].map do |xf|
          "<xf numFmtId=\"#{xf[:num_fmt_id]}\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\"" \
            "#{xf[:num_fmt_id] != 0 ? ' applyNumberFormat="1"' : ''}/>"
        end.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <styleSheet xmlns="#{MAIN_NS}">
            <numFmts count="#{@styles[:num_fmts].size}">#{num_fmts}</numFmts>
            <fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
            <fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>
            <borders count="1"><border/></borders>
            <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
            <cellXfs count="#{@styles[:xfs].size}">#{xfs}</cellXfs>
            <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
          </styleSheet>
        XML
      end

      def shared_strings_xml
        entries = @shared.map { |text| "<si><t xml:space=\"preserve\">#{esc(text)}</t></si>" }.join
        <<~XML
          <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
          <sst xmlns="#{MAIN_NS}" count="#{@shared.size}" uniqueCount="#{@shared.size}">#{entries}</sst>
        XML
      end
    end
  end

  module Csv
    module_function

    def write(path, headers, rows, bom: false)
      FileUtils.mkdir_p(File.dirname(path))
      content = +(bom ? "﻿" : '')
      content << (headers + rows.first(0)).join(',')
      content << "\n"
      rows.each do |row|
        content << row.map { |value| quote(value) }.join(',') << "\n"
      end
      File.write(path, content, encoding: 'UTF-8')
      path
    end

    def quote(value)
      text = value.to_s
      return text unless text =~ /[",\n]/

      '"' + text.gsub('"', '""') + '"'
    end
  end

  # Builds the complete canonical scenario under +dir+. Returns a hash of paths
  # and the expected canonical facts for assertions.
  def self.build(dir)
    FileUtils.mkdir_p(dir)
    data_dir = File.join(dir, 'data')
    FileUtils.mkdir_p(data_dir)

    jia_path = File.join(data_dir, '甲册-库存盘点-1900.xlsx')
    yi_path = File.join(data_dir, '乙册-库存盘点-1904-新版.xlsx')
    register_path = File.join(data_dir, '发件登记.csv')
    changes_path = File.join(data_dir, '变动单-第一轮.csv')
    signoff_path = File.join(data_dir, '签收记录-第二轮.csv')
    job_path = File.join(dir, 'job.json')

    build_jia(jia_path)
    build_yi(yi_path)
    Csv.write(
      register_path,
      %w[工作表永久编号 原单号 册别 表名],
      [
        ['1', 'YD-2026-001', '甲', '库存盘点表'],
        ['1', 'YD-2026-002', '甲', '库存盘点表'],
        ['1', 'YD-2026-003', '甲', '库存盘点表'],
        ['1', 'YD-2026-004', '甲', '库存盘点表'],
        ['2', 'YD-2026-001', '乙', '接收台盘点新版'],
        ['2', 'YD-2026-002', '乙', '接收台盘点新版'],
        ['2', 'YD-2026-003', '乙', '接收台盘点新版'],
        ['2', 'YD-2026-004', '乙', '接收台盘点新版'],
        ['3', 'YD-2026-001', '乙', '库存盘点表（重复页）'],
        ['4', 'YD-2026-005', '乙', '待核附表']
      ],
      bom: true
    )

    Csv.write(
      changes_path,
      %w[变动单号 项次 原单号 核对字段 甲格地址 乙格地址 备注],
      [
        ['BD-001', '1', 'YD-2026-001', '盘点日期', 'B2', 'C2', '甲1900序号1462格式14；乙1904序号0格式14，同一天'],
        ['BD-002', '2', 'YD-2026-001', '箱数', 'C2', 'B2', '甲普通箱数1462；乙主表报0；乙另有重复页报不同箱数'],
        ['BD-003', '3', 'YD-2026-002', '盘点日期', 'B3', '', '乙对应日期格真的没有来件值'],
        ['BD-004', '4', 'YD-2026-003', '箱数', 'C4', '', '乙对应箱数格真的没有来件值'],
        ['BD-005', '5', 'YD-2026-004', '格式留痕', 'F5', 'F5', '乙空格仅留下自定义日期非默认格式'],
        ['BD-006', '6', 'YD-2026-005', '箱数', '', 'B2', '已登记待核附表部件暂不可访问且未撤销'],
        ['BD-007', '7', 'YD-2026-004', '盘点日期', 'B5', 'C5', '跨系统同日对照，应判未改'],
        ['BD-008', '8', 'YD-2026-002', '箱数', 'C3', 'B3', '普通数量一致对照']
      ]
    )

    Csv.write(
      signoff_path,
      %w[签收记录号 动作 撤销工作表永久编号 原单号 保留工作表永久编号 格地址 补证值 值类型 说明],
      [
        ['QS-2026-01', '撤销', '3', '', '', '', '', '', '明确撤销乙册重复工作表编号3（与甲同名库存盘点表的重复页）'],
        ['QS-2026-02', '保留', '', 'YD-2026-001', '2', '', '', '', '递交应保留的原件编号 YD-2026-001，归属永久编号2'],
        ['QS-2026-03', '补证', '', 'YD-2026-001', '2', 'B2', '0', 'n', '可读格补证：乙主表箱数显式零，重开不得空白'],
        ['QS-2026-04', '补证', '', 'YD-2026-001', '2', 'C2', '0', 'n', '可读格补证：乙主表日期1904序号0、格式14']
      ]
    )

    out_path = File.join(dir, 'out', '核对卷.xlsx')
    json_path = File.join(dir, 'out', '核对卷.json')
    File.write(
      job_path,
      JSON.pretty_generate(
        {
          case_id: 'GSB1109-PERSONAL-62448',
          title: '库存盘点两版差异核对卷（甲1900/乙1904）',
          jia: jia_path,
          yi: yi_path,
          register: register_path,
          changes: [changes_path],
          signoffs: [signoff_path],
          out: out_path,
          json: json_path
        }
      ),
      encoding: 'UTF-8'
    )

    {
      dir: dir, data_dir: data_dir, job: job_path,
      jia: jia_path, yi: yi_path, register: register_path,
      changes: changes_path, signoffs: signoff_path,
      out: out_path, json: json_path,
      facts: {
        hero_order: 'YD-2026-001',
        jia_date_serial: '1462', jia_date_fmt: 14, jia_date_system: 1900,
        yi_date_serial: '0', yi_date_fmt: 14, yi_date_system: 1904,
        same_day: '1904-01-01',
        jia_cartons: '1462', yi_cartons: '0',
        duplicate_pid: '3', duplicate_cartons: '99',
        main_yi_pid: '2', pending_pid: '4',
        missing_items: [
          { record: 'BD-003', order: 'YD-2026-002', field: :date, missing_cell: 'C3' },
          { record: 'BD-004', order: 'YD-2026-003', field: :cartons, missing_cell: 'B4' }
        ],
        format_only_cell: 'F5'
      }
    }
  end

  def self.build_jia(path)
    book = RawXlsx::Book.new(date1904: false)
    cells = {
      'A1' => { text: '原单号', s: 4 }, 'B1' => { text: '盘点日期', s: 4 },
      'C1' => { text: '箱数', s: 4 }, 'D1' => { text: '备注', s: 4 },
      'E1' => { text: '盘点钟点', s: 4 }, 'F1' => { text: '格式留痕', s: 4 },
      # Hero row: date serial 1462 under the 1900 system with built-in format 14
      'A2' => { text: 'YD-2026-001', s: 4 },
      'B2' => { v: '1462', s: 2 },
      'C2' => { v: '1462', s: 0 },
      'D2' => { text: '甲册主行：日期序号与普通箱数同为1462', s: 0 },
      'E2' => { v: '0.5', s: 3 },
      # Second order: real date 2025-01-01 (1900 serial 45658), cartons 30
      'A3' => { text: 'YD-2026-002', s: 4 },
      'B3' => { v: '45658', s: 2 },
      'C3' => { v: '30', s: 0 },
      'D3' => { text: '乙册缺日期来件', s: 0 },
      'E3' => { v: '0.375', s: 3 },
      # Third order: 2025-02-01 serial 45689, cartons 24
      'A4' => { text: 'YD-2026-003', s: 4 },
      'B4' => { v: '45689', s: 2 },
      'C4' => { v: '24', s: 0 },
      'D4' => { text: '乙册缺箱数来件', s: 0 },
      # Fourth order: 2025-03-01 serial 45717, cartons 18; F5 has no cell in 甲
      'A5' => { text: 'YD-2026-004', s: 4 },
      'B5' => { v: '45717', s: 2 },
      'C5' => { v: '18', s: 0 },
      'D5' => { text: '空格格式对照', s: 0 },
      'E5' => { v: '0.75', s: 3 }
    }
    book.add_sheet(name: '库存盘点表', sheet_id: '1', rid: 'rId1',
                   target: 'worksheets/sheet1.xml', cells: cells)
    book.write(path)
  end

  def self.build_yi(path)
    book = RawXlsx::Book.new(date1904: true)

    main_cells = {
      # Header columns are reordered: A 原单号, B 箱数, C 盘点日期, D 备注, E 钟点, F 格式留痕
      'A1' => { text: '原单号', s: 4 }, 'B1' => { text: '箱数', s: 4 },
      'C1' => { text: '盘点日期', s: 4 }, 'D1' => { text: '备注', s: 4 },
      'E1' => { text: '盘点钟点', s: 4 }, 'F1' => { text: '格式留痕', s: 4 },
      # Hero: cartons explicit zero at B2 (ordinary number); date serial 0 with
      # format 14 at C2 under the 1904 system == 1904-01-01 == 甲 B2 1462.
      'A2' => { text: 'YD-2026-001', s: 4 },
      'B2' => { v: '0', s: 0 },
      'C2' => { v: '0', s: 2 },
      'D2' => { text: '乙新版主表：箱数真实更正为0', s: 0 },
      'E2' => { v: '0.5', s: 3 },
      # YD-002: cartons B3=30 matches; date C3 intentionally absent
      'A3' => { text: 'YD-2026-002', s: 4 },
      'B3' => { v: '30', s: 0 },
      'D3' => { text: '日期格无来件', s: 0 },
      'E3' => { v: '0.375', s: 3 },
      # YD-003: date C4 = 44227 (1904 serial for 2025-02-01) matches 甲 B4;
      # cartons B4 intentionally absent
      'A4' => { text: 'YD-2026-003', s: 4 },
      'C4' => { v: '44227', s: 2 },
      'D4' => { text: '箱数格无来件', s: 0 },
      'E4' => { v: '0.25', s: 3 },
      # YD-004: date C5 = 44255 (2025-03-01 in 1904); cartons B5=18;
      # F5 is an empty cell carrying only a custom date non-default format.
      'A5' => { text: 'YD-2026-004', s: 4 },
      'B5' => { v: '18', s: 0 },
      'C5' => { v: '44255', s: 2 },
      'D5' => { text: '空格仅留格式', s: 0 },
      'E5' => { v: '0.75', s: 3 },
      'F5' => { style_only: true, s: 5 }
    }
    book.add_sheet(name: '接收台盘点新版', sheet_id: '2', rid: 'rId1',
                   target: 'worksheets/sheet2.xml', cells: main_cells)

    duplicate_cells = {
      'A1' => { text: '原单号', s: 4 }, 'B1' => { text: '盘点日期', s: 4 },
      'C1' => { text: '箱数', s: 4 }, 'D1' => { text: '备注', s: 4 },
      # Duplicate page repeats the hero order with a different carton count 99.
      'A2' => { text: 'YD-2026-001', s: 4 },
      'B2' => { v: '0', s: 2 },
      'C2' => { v: '99', s: 0 },
      'D2' => { text: '重复页：同名表但永久编号3，箱数与主表不一致', s: 0 }
    }
    book.add_sheet(name: '库存盘点表', sheet_id: '3', rid: 'rId2',
                   target: 'worksheets/sheet3.xml', cells: duplicate_cells)

    # Registered sheet 4 is referenced by workbook/rels/content-types but its
    # worksheet part is absent from the zip -> temporarily inaccessible.
    book.add_missing_sheet(name: '待核附表', sheet_id: '4', rid: 'rId3',
                           target: 'worksheets/sheet4.xml')

    book.write(path)
  end
end
