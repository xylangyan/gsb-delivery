# frozen_string_literal: true

require "json"
require "zip"
require "nokogiri"
require "roo"

# Independent verification through Roo's own entries:
#   default entry  -> Roo::Excelx.new(path)                 (marks wrapped in HTML)
#   plain entry    -> Roo::Excelx.new(path, disable_html_wrapper: true)
class Verify
  CELLS = [
    ["表一", "A1", "表一!A1"],
    ["表二", "B1", "表二!B1"],
    ["表三", "C1", "表三!C1"]
  ].freeze

  def initialize(case_dir, out_dir)
    @case_dir = case_dir
    @out_dir = out_dir
    @order = JSON.parse(File.read(File.join(case_dir, "change_order.json")))
    @receipts = JSON.parse(File.read(File.join(case_dir, "local_receipts.json"))).fetch("receipts")
  end

  def roo_readings(path)
    default = Roo::Excelx.new(path)
    plain = Roo::Excelx.new(path, disable_html_wrapper: true)
    CELLS.to_h do |sheet, ref, label|
      row = ref[/\d+/].to_i
      col = Roo::Utils.letter_to_number(ref[/[A-Z]+/])
      [label, {
        "default_roo" => default.cell(row, col, sheet),
        "plaintext" => plain.cell(row, col, sheet)
      }]
    end
  end

  def raw_state(path)
    Zip::File.open(path) do |zip|
      sst = Nokogiri::XML(zip.read("xl/sharedStrings.xml")).remove_namespaces!
      slots = sst.xpath("/sst/si").map { |si| si.to_xml.gsub(/\s+/, "") }
      pointers = {}
      zip.entries.map(&:name).grep(%r{\Axl/worksheets/sheet\d+\.xml\z}).sort.each do |entry|
        doc = Nokogiri::XML(zip.read(entry)).remove_namespaces!
        doc.xpath("//c[@t='s']").each do |cell|
          pointers["#{entry}:#{cell.attribute('r').value}"] = cell.at_xpath("./v").content.to_i
        end
      end
      { "slot_count" => slots.length, "slots" => slots, "pointers" => pointers }
    end
  end

  def entry_crc(path)
    Zip::File.open(path) { |zip| zip.entries.to_h { |e| [e.name, e.crc] } }
  end

  def call
    original = File.join(@case_dir, @order.fetch("workbook"))
    candidate = File.join(@out_dir, "batch_qa_candidate_min_fee.xlsx")
    audit = JSON.parse(File.read(File.join(@out_dir, "plan_audit.json")))

    report = {
      "original_roo" => roo_readings(original),
      "candidate_roo" => roo_readings(candidate),
      "original_raw" => raw_state(original),
      "candidate_raw" => raw_state(candidate),
      "receipt_checks" => check_receipts(candidate),
      "correction_checks" => check_correction(candidate),
      "changed_entries" => diff_entries(original, candidate),
      "feasibility" => {
        "candidate_plans_enumerated" => audit.fetch("candidate_count"),
        "fully_feasible_plan" => audit.fetch("feasible_plan"),
        "blocking_receipt" => "R3-C1-plain-only",
        "blocking_cell" => "表三!C1",
        "actual_slot_1_fragment" => audit.fetch("relaxed_min_fee_plan").fetch("slot_fragment").fetch(1),
        "actual_slot_1_default_reading" => audit.fetch("relaxed_min_fee_plan")
                                                  .fetch("receipt_verdicts")
                                                  .find { |v| v.fetch("receipt_id") == "R3-C1-plain-only" }
                                                  .fetch("default_reading")
      }
    }
    File.write(File.join(@out_dir, "verification.json"), JSON.pretty_generate(report))
    File.write(File.join(@out_dir, "verification.md"), markdown(report))
    report
  end

  def check_receipts(path)
    readings = roo_readings(path)
    @receipts.map do |receipt|
      actual = readings.fetch(receipt.fetch("cell"))
      ok =
        case receipt.fetch("mode")
        when "default_roo"
          actual.fetch("default_roo") == receipt.fetch("expect_default")
        when "plaintext"
          actual.fetch("plaintext") == receipt.fetch("expect_plain")
        when "plaintext_only"
          actual.fetch("plaintext") == receipt.fetch("expect_plain") &&
            !actual.fetch("default_roo").include?("<")
        end
      {
        "receipt_id" => receipt.fetch("id"),
        "cell" => receipt.fetch("cell"),
        "mode" => receipt.fetch("mode"),
        "actual_default_roo" => actual.fetch("default_roo"),
        "actual_plaintext" => actual.fetch("plaintext"),
        "ok" => ok
      }
    end
  end

  def check_correction(path)
    readings = roo_readings(path)
    correction = @order.fetch("corrections").first
    actual = readings.fetch(correction.fetch("cell"))
    {
      "correction_id" => correction.fetch("id"),
      "cell" => correction.fetch("cell"),
      "want_default" => correction.fetch("want_default_reading"),
      "actual_default_roo" => actual.fetch("default_roo"),
      "actual_plaintext" => actual.fetch("plaintext"),
      "ok" => actual.fetch("default_roo") == correction.fetch("want_default_reading")
    }
  end

  def diff_entries(original, candidate)
    before = entry_crc(original)
    after = entry_crc(candidate)
    (before.keys | after.keys).map do |name|
      { "entry" => name, "changed" => before[name] != after[name] }
    end
  end

  def markdown(report)
    lines = []
    lines << "# 共享字符串槽验收核验（Roo 原入口）"
    lines << ""
    lines << "## Roo 双入口实测读法"
    lines << ""
    lines << "| 单元格 | 原件默认 | 原件纯文本 | 副本默认 | 副本纯文本 |"
    lines << "|---|---|---|---|---|"
    report.fetch("original_roo").each_key do |cell|
      o = report.fetch("original_roo").fetch(cell)
      c = report.fetch("candidate_roo").fetch(cell)
      lines << "| #{cell} | #{o['default_roo']} | #{o['plaintext']} | #{c['default_roo']} | #{c['plaintext']} |"
    end
    lines << ""
    lines << "## 本地签单核验"
    lines << ""
    report.fetch("receipt_checks").each do |check|
      lines << "- #{check.fetch('receipt_id')} [#{check.fetch('cell')}, #{check.fetch('mode')}]: " \
               "#{check.fetch('ok') ? '通过' : '冲突'}；默认读法=#{check.fetch('actual_default_roo')}，纯文本=#{check.fetch('actual_plaintext')}"
    end
    lines << ""
    lines << "## 改动单核验"
    lines << ""
    check = report.fetch("correction_checks")
    lines << "- #{check.fetch('correction_id')} [#{check.fetch('cell')}]: " \
             "#{check.fetch('ok') ? '通过' : '未达'}；目标默认=#{check.fetch('want_default')}，实际=#{check.fetch('actual_default_roo')}"
    lines << ""
    lines << "## 结构不变量"
    lines << ""
    lines << "- 槽位数：原件 #{report.fetch('original_raw').fetch('slot_count')}，副本 #{report.fetch('candidate_raw').fetch('slot_count')}（未新增、未重排）"
    lines << "- 槽 2（QB）片段：#{report.fetch('candidate_raw').fetch('slots').fetch(2)}"
    lines << "- B1/C1 指针：#{report.fetch('candidate_raw').fetch('pointers').inspect}"
    lines << ""
    lines << "## 改动条目（CRC 比对）"
    lines << ""
    report.fetch("changed_entries").each do |entry|
      lines << "- #{entry.fetch('entry')}: #{entry.fetch('changed') ? '已改' : '字节不变'}"
    end
    lines << ""
    lines << "## 冲突结论"
    lines << ""
    feas = report.fetch("feasibility")
    lines << "- 枚举候选 #{feas.fetch('candidate_plans_enumerated')} 个，全可行方案：#{feas.fetch('fully_feasible_plan').nil? ? '无' : '有'}"
    lines << "- 冲突格：#{feas.fetch('blocking_cell')}；挡单：#{feas.fetch('blocking_receipt')}"
    lines << "- 该格实际共享项（槽 1）：#{feas.fetch('actual_slot_1_fragment')}，默认 Roo 读法=#{feas.fetch('actual_slot_1_default_reading')}，旧回条只接受不带标记的 QA"
    lines.join("\n")
  end
end

if __FILE__ == $PROGRAM_NAME
  base = File.join(__dir__)
  report = Verify.new(File.join(base, "case"), File.join(base, "out")).call
  report.fetch("receipt_checks").each { |c| puts "#{c.fetch('receipt_id')}: #{c.fetch('ok')}" }
  puts "correction: #{report.fetch('correction_checks').fetch('ok')}"
  puts "changed entries: #{report.fetch('changed_entries').select { |e| e.fetch('changed') }.map { |e| e.fetch('entry') }.inspect}"
end
