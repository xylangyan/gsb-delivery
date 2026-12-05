# frozen_string_literal: true

require "json"
require "fileutils"
require "zip"

# Builds the acceptance case described in the change-order brief:
# three fixed shared-string slots, three sheets, local verification receipts.
module BuildCase
  module_function

  NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
  RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

  RPR_BOLD = %(<rPr><b/><sz val="11"/><rFont val="Calibri"/><family val="2"/></rPr>)
  RPR_ITALIC = %(<rPr><i/><sz val="11"/><rFont val="Calibri"/><family val="2"/></rPr>)

  # Approved full <si> fragments carried by the change order. Same text may
  # appear with different marks; several corrections may reuse one fragment.
  def fragments
    {
      "F_BOLD_QA" => {
        "text" => "QA", "marks" => %w[b],
        "si_xml" => "<si><r>#{RPR_BOLD}<t>QA</t></r></si>"
      },
      "F_PLAIN_QA" => {
        "text" => "QA", "marks" => [],
        "si_xml" => "<si><t>QA</t></si>"
      },
      "F_ITALIC_QA" => {
        "text" => "QA", "marks" => %w[i],
        "si_xml" => "<si><r>#{RPR_ITALIC}<t>QA</t></r></si>"
      }
    }
  end

  def shared_strings_xml
    slots = [
      fragments.fetch("F_BOLD_QA").fetch("si_xml"),   # slot 0: bold QA
      fragments.fetch("F_PLAIN_QA").fetch("si_xml"),  # slot 1: plain QA
      "<si><t>QB</t></si>"                            # slot 2: plain QB
    ]
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<sst xmlns="#{NS}" count="3" uniqueCount="3">#{slots.join}</sst>)
  end

  def workbook_xml
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<workbook xmlns="#{NS}" xmlns:r="#{RNS}"><sheets>) +
      [["表一", "1", "rId1"],
       ["表二", "2", "rId2"],
       ["表三", "3", "rId3"]].map do |name, sid, rid|
        %(<sheet name="#{name}" sheetId="#{sid}" r:id="#{rid}"/>)
      end.join +
      %(</sheets></workbook>)
  end

  def workbook_rels
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">) +
      [["rId1", "worksheets/sheet1.xml"],
       ["rId2", "worksheets/sheet2.xml"],
       ["rId3", "worksheets/sheet3.xml"],
       ["rId4", "sharedStrings.xml"],
       ["rId5", "styles.xml"]].map do |id, target|
        type = target.end_with?("sharedStrings.xml") ? "sharedString" :
               target.end_with?("styles.xml") ? "styles" : "worksheet"
        %(<Relationship Id="#{id}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/#{type}" Target="#{target}"/>)
      end.join +
      %(</Relationships>)
  end

  def root_rels
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">) +
      %(<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>) +
      %(</Relationships>)
  end

  def content_types
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">) +
      %(<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>) +
      %(<Default Extension="xml" ContentType="application/xml"/>) +
      %(<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>) +
      %(<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>) +
      %(<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>) +
      %(<Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>) +
      %(<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>) +
      %(<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>) +
      %(</Types>)
  end

  def styles_xml
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<styleSheet xmlns="#{NS}">) +
      %(<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>) +
      %(<fills count="1"><fill><patternFill patternType="none"/></fill></fills>) +
      %(<borders count="1"><border/></borders>) +
      %(<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>) +
      %(<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>) +
      %(</styleSheet>)
  end

  def sheet_xml(cell_ref, pointer)
    %(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n) +
      %(<worksheet xmlns="#{NS}" xmlns:r="#{RNS}">) +
      %(<dimension ref="#{cell_ref}"/><sheetData><row r="1">) +
      %(<c r="#{cell_ref}" t="s"><v>#{pointer}</v></c>) +
      %(</row></sheetData></worksheet>)
  end

  def change_order
    {
      "workbook" => "batch_qa.xlsx",
      "slot_limit" => 3,
      "no_new_slots" => true,
      "no_reorder" => true,
      "fee_per_pointer_change" => 1,
      "fee_per_shared_string_replacement" => 1,
      "approved_fragments" => fragments,
      "pointer_locks" => {
        "表二!B1" => 0,
        "表三!C1" => 1
      },
      "pointer_blacklist" => {
        "表一!A1" => [2]
      },
      "corrections" => [
        {
          "id" => "CO-1",
          "cell" => "表一!A1",
          "want" => "italic QA",
          "want_default_reading" => "<html><i>QA</i></html>",
          "allowed_pointers" => [0, 1]
        }
      ]
    }
  end

  # mode:
  #   default_roo    -> signed against Roo's default entry (HTML marks kept)
  #   plaintext      -> signed against Roo with disable_html_wrapper
  #   both           -> signed against both entries
  #   plaintext_only -> accepts unmarked QA only; any mark under default entry rejects
  def receipts
    {
      "workbook" => "batch_qa.xlsx",
      "receipts" => [
        {
          "id" => "R1-B1-bold-default",
          "cell" => "表二!B1",
          "locked_pointer" => 0,
          "mode" => "default_roo",
          "expect_default" => "<html><b>QA</b></html>",
          "note" => "B1 已签粗体 QA，指针不能移"
        },
        {
          "id" => "R2-C1-plain",
          "cell" => "表三!C1",
          "locked_pointer" => 1,
          "mode" => "plaintext",
          "expect_plain" => "QA",
          "note" => "旧签单此时只核纯文本 QA"
        },
        {
          "id" => "R3-C1-plain-only",
          "cell" => "表三!C1",
          "locked_pointer" => 1,
          "mode" => "plaintext_only",
          "expect_plain" => "QA",
          "reject_marked_default" => true,
          "note" => "普通 Roo 旧回条，明确只接受不带标记的 QA"
        }
      ]
    }
  end

  def call(dir)
    FileUtils.mkdir_p(dir)
    path = File.join(dir, "batch_qa.xlsx")
    Zip::File.open(path, create: true) do |zip|
      write = ->(name, content) { zip.get_output_stream(name) { |io| io.write(content) } }
      write.call("[Content_Types].xml", content_types)
      write.call("_rels/.rels", root_rels)
      write.call("xl/workbook.xml", workbook_xml)
      write.call("xl/_rels/workbook.xml.rels", workbook_rels)
      write.call("xl/styles.xml", styles_xml)
      write.call("xl/sharedStrings.xml", shared_strings_xml)
      write.call("xl/worksheets/sheet1.xml", sheet_xml("A1", 0))
      write.call("xl/worksheets/sheet2.xml", sheet_xml("B1", 0))
      write.call("xl/worksheets/sheet3.xml", sheet_xml("C1", 1))
    end
    File.write(File.join(dir, "change_order.json"), JSON.pretty_generate(change_order))
    File.write(File.join(dir, "local_receipts.json"), JSON.pretty_generate(receipts))
    path
  end
end

if __FILE__ == $PROGRAM_NAME
  target = ARGV[0] || File.join(__dir__, "case")
  puts BuildCase.call(target)
end
