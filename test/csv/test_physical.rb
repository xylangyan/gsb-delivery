# -*- coding: utf-8 -*-
# frozen_string_literal: false

require_relative "helper"

class TestCSVPhysicalColumns < Test::Unit::TestCase
  def setup
    super
    @rich_remark = "回填内容：\n第一行带 \"引号\" 与\n真实换行"
    @source_quoted_empty = <<~CSV
      备注,数量,备注
      旧账-A-001,12,供应方原备注一
      旧账-B-002,7
      旧账-C-003,3,""
    CSV
    @source_bare_empty = <<~CSV
      备注,数量,备注
      旧账-A-001,12,供应方原备注一
      旧账-B-002,7
      旧账-C-003,3,
    CSV
    @target = ["备注", 2]
  end

  def test_physical_indices_locate_second_duplicate_header
    row = CSV.parse_line(@source_quoted_empty, headers: true)
    assert_equal([0, 2], row.physical_indices("备注"))
    assert_equal([1], row.physical_indices("数量"))
    assert_equal(0, row.physical_index("备注"))
    assert_equal(2, row.physical_index("备注", 2))
    assert_nil(row.physical_index("备注", 3))

    table = CSV.parse(@source_quoted_empty, headers: true)
    assert_equal([0, 2], table.physical_indices("备注"))
    assert_equal(2, table.physical_index("备注", 2))

    sheet = CSV::Physical::Sheet.parse(@source_quoted_empty)
    assert_equal(["备注", "数量", "备注"], sheet.display_headers)
    columns = sheet.columns
    assert_equal(3, columns.size)

    first = sheet.resolve("备注", occurrence: 1)
    second = sheet.resolve("备注", occurrence: 2)
    assert_equal(0, first.index)
    assert_equal(1, sheet.resolve("数量").index)
    assert_equal(2, second.index)
    assert_equal("备注", second.name)
    assert_equal("备注", second.raw_name)
    assert_equal(2, second.occurrence)
    assert_equal(2, second.occurrence_count)
    assert_true(second.duplicate?)
    assert_equal("备注#2", second.spec)

    assert_equal(2, sheet.resolve("备注#2").index)
    assert_equal(2, sheet.resolve("备注[2]").index)
    assert_equal(2, sheet.resolve([ "备注", 2 ]).index)
    assert_equal(2, sheet.resolve(name: "备注", occurrence: 2).index)
    assert_equal(2, sheet.resolve({ name: "备注", occurrence: 2 }).index)
    assert_equal(2, sheet.resolve(2).index)
    assert_equal(2, sheet.resolve(second).index)

    assert_equal([0, 2], sheet.resolve_all("备注").map(&:index))
  end

  def test_initial_slot_evidence_distinguishes_missing_from_explicit_empty
    quoted = CSV::Physical::Sheet.parse(@source_quoted_empty)
    bare = CSV::Physical::Sheet.parse(@source_bare_empty)

    second_record_quoted = quoted.record(2).slot(2)
    assert_true(second_record_quoted.missing?)
    assert_false(second_record_quoted.present?)
    assert_equal(:missing, second_record_quoted.state)

    third_record_quoted = quoted.record(3).slot(2)
    assert_true(third_record_quoted.present?)
    assert_true(third_record_quoted.explicit_empty?)
    assert_equal(:empty, third_record_quoted.state)
    assert_equal("", third_record_quoted.value)
    assert_equal("", third_record_quoted.raw_value)

    third_record_bare = bare.record(3).slot(2)
    assert_true(third_record_bare.present?)
    assert_true(third_record_bare.explicit_empty?)
    assert_equal(:empty, third_record_bare.state)
    assert_nil(third_record_bare.raw_value)

    assert_equal(:value, quoted.record(1).slot(2).state)
  end

  def test_replace_first_record_second_remark_with_multiline_quoted_content
    sheet = CSV::Physical::Sheet.parse(@source_quoted_empty)
    target = sheet.resolve(*@target)

    change = sheet.update(1, target, @rich_remark)
    assert_equal(:updated, change.kind)
    assert_equal(1, change.record_number)
    assert_equal(2, change.column.index)

    csv_text = sheet.to_csv
    assert_include(csv_text, %("回填内容：\n第一行带 ""引号"" 与\n真实换行"))

    reread = CSV.parse(csv_text, headers: true)
    assert_equal(3, reread.size, "re-reading the exported CSV must still yield three records")

    old_remarks = reread.map { |row| row["备注"] }
    assert_equal(["旧账-A-001", "旧账-B-002", "旧账-C-003"], old_remarks)

    first = reread[0]
    assert_equal("旧账-A-001", first["备注"], "the first (old-ledger) 备注 must not move or change")
    assert_equal(@rich_remark, first["备注", 1], "the second physical 备注 must hold the rich content")
    second_index = first.physical_index("备注", 2)
    assert_equal(2, second_index)
    assert_equal(@rich_remark, first[second_index])

    evidence = CSV::Physical::Sheet.parse(csv_text)
    assert_equal(@rich_remark, evidence.record(1).slot(2).value)
    assert_equal(["旧账-A-001", "旧账-B-002", "旧账-C-003"],
                 evidence.records.map { |record| record.row[0] })
  end

  def test_add_tail_annotation_to_second_record_and_keep_third_empty
    sheet = CSV::Physical::Sheet.parse(@source_quoted_empty)
    target = sheet.resolve("备注", occurrence: 2)

    assert_equal(:missing, sheet.record(2).slot(target).state)

    annotation = "二批补充短批注"
    change = sheet.update(2, "备注#2", annotation)
    assert_equal(:filled_missing, change.kind)
    assert_equal(2, change.record_number)
    assert_equal(2, change.column.index)
    assert_equal(:missing, change.before.state)
    assert_equal(:value, change.after.state)

    csv_text = sheet.to_csv
    lines = csv_text.lines
    assert_equal("备注,数量,备注\n", lines.first)
    assert_include(lines[2], "旧账-B-002,7,#{annotation}\n")
    assert_include(lines[3], "旧账-C-003,3,\"\"\n", "row 3 keeps its original explicit empty text")

    reread = CSV.parse(csv_text, headers: true)
    assert_equal(3, reread.size)
    assert_equal("旧账-B-002", reread[1]["备注"])
    assert_equal(annotation, reread[1]["备注", 1])
    assert_equal("旧账-C-003", reread[2]["备注"])
    assert_equal("", reread[2]["备注", 1], "row 3 second slot stays explicit empty")

    evidence = CSV::Physical::Sheet.parse(csv_text)
    assert_equal(:value, evidence.record(2).slot(2).state)
    assert_equal(annotation, evidence.record(2).slot(2).value)
    third = evidence.record(3).slot(2)
    assert_equal(:empty, third.state)
    assert_true(third.explicit_empty?)

    assert_equal(["旧账-A-001", "旧账-B-002", "旧账-C-003"],
                 reread.map { |row| row["备注"] })
  end

  def test_bare_trailing_comma_is_explicit_slot_not_missing
    sheet = CSV::Physical::Sheet.parse(@source_bare_empty)
    sheet.update(2, 2, "尾部批注")
    csv_text = sheet.to_csv

    reread = CSV::Physical::Sheet.parse(csv_text)
    assert_equal("尾部批注", reread.record(2).slot(2).value)
    third = reread.record(3).slot(2)
    assert_equal(:empty, third.state)
    assert_true(third.present?)
    assert_false(third.missing?)

    original_comparison = CSV::Physical.compare(@source_bare_empty, csv_text)
    second_change = original_comparison.slot_change(2, 2)
    assert_equal(:filled_missing, second_change.kind)
    assert_true(second_change.absent_before?)

    third_change = original_comparison.slot_change(3, 2)
    assert_false(third_change.before.missing?)
    assert_true(third_change.after.explicit_empty?)
  end

  def test_explicit_clear_in_next_round_differs_from_never_provided_slot
    round_before = <<~CSV
      备注,数量,备注
      旧账-A-001,12,供应方原备注一
      旧账-B-002,7
      旧账-C-003,3,待清空的回填内容
    CSV
    round_after = <<~CSV
      备注,数量,备注
      旧账-A-001,12,供应方原备注一
      旧账-B-002,7,二批补充短批注
      旧账-C-003,3,""
    CSV

    comparison = CSV::Physical.compare(round_before, round_after)
    assert_true(comparison.changed?)
    assert_equal([2, 3], comparison.changed_record_numbers)
    assert_equal([2], comparison.changed_column_indices)

    cleared = comparison.slot_change(3, 2)
    assert_equal(:cleared, cleared.kind)
    assert_true(cleared.cleared?)
    assert_equal(:value, cleared.before.state)
    assert_equal("待清空的回填内容", cleared.before.value)
    assert_equal(:empty, cleared.after.state)
    assert_true(cleared.explicit_empty_after?)
    assert_false(cleared.after.missing?)

    filled_tail = comparison.slot_change(2, 2)
    assert_equal(:filled_missing, filled_tail.kind)
    assert_true(filled_tail.absent_before?)
    assert_equal(:missing, filled_tail.before.state)
    assert_equal("二批补充短批注", filled_tail.after.value)

    assert_equal(
      [:cleared, :filled_missing],
      comparison.changes.map(&:kind).sort,
    )
  end

  def test_clear_action_is_recorded_with_physical_column_and_record_number
    sheet = CSV::Physical::Sheet.parse(@source_quoted_empty)
    target = sheet.resolve("备注", occurrence: 2)

    change = sheet.update(3, target, "")
    assert_equal(:cleared, change.kind)
    assert_equal(3, change.record_number)
    assert_equal(2, change.column.index)
    assert_equal("备注", change.column.name)
    assert_equal(2, change.column.occurrence)
    assert_equal("", change.new_value)

    manifest = sheet.manifest([target])
    assert_equal(3, manifest[:record_count])
    assert_equal(2, manifest[:modified_physical_column][:index])
    assert_equal("备注#2", manifest[:modified_physical_column][:spec])
    assert_equal([3], manifest[:record_numbers])
    assert_equal(1, manifest[:change_count])
  end

  def test_header_conversion_collision_keeps_original_physical_position
    case_source = <<~CSV
      Remark,Qty,REMARK
      旧A,10,回填A
      旧B,7
      旧C,3,""
    CSV
    sheet = CSV::Physical::Sheet.parse(case_source, header_converters: :downcase)
    assert_equal(["remark", "qty", "remark"], sheet.display_headers)
    assert_equal(["Remark", "Qty", "REMARK"], sheet.raw_headers)

    target = sheet.resolve("remark", occurrence: 2)
    assert_equal(2, target.index)
    assert_equal("REMARK", target.raw_name)

    rich = "大小写转换后仍定位原槽\n第二行 \"quote\""
    sheet.update(1, target, rich)
    csv_text = sheet.to_csv
    assert_equal("Remark,Qty,REMARK\n", csv_text.lines.first,
                 "export keeps the original physical header tokens")

    reread = CSV.parse(csv_text, headers: true, header_converters: :downcase)
    assert_equal(3, reread.size)
    assert_equal("旧A", reread[0]["remark"], "first physical slot (old ledger) untouched")
    assert_equal(rich, reread[0]["remark", 1], "second physical slot got the edit")

    alias_converter = lambda do |header|
      { "备注(旧账)" => "备注", "数量" => "数量", "备注(回填)" => "备注" }[header] || header
    end
    alias_source = <<~CSV
      备注(旧账),数量,备注(回填)
      旧账一,10,原回填一
      旧账二,7
      旧账三,3,
    CSV
    aliased = CSV::Physical::Sheet.parse(alias_source, header_converters: alias_converter)
    assert_equal(["备注", "数量", "备注"], aliased.display_headers)
    assert_equal(["备注(旧账)", "数量", "备注(回填)"], aliased.raw_headers)

    aliased_target = aliased.resolve("备注", occurrence: 2)
    assert_equal(2, aliased_target.index)
    assert_equal("备注(回填)", aliased_target.raw_name)
    assert_equal(2, aliased.resolve("备注(回填)").index,
                 "the original (pre-conversion) name still resolves to its physical slot")
    assert_equal(0, aliased.resolve("备注(旧账)").index)

    aliased.update(1, aliased_target, "别名转换后的回填内容")
    exported = aliased.to_csv
    assert_equal("备注(旧账),数量,备注(回填)\n", exported.lines.first)
    back = CSV.parse(exported, headers: true, header_converters: alias_converter)
    assert_equal("别名转换后的回填内容", back[0]["备注", 1])
    assert_equal("旧账一", back[0]["备注"])
  end

  def test_name_normalizer_only_affects_display_matching
    sheet = CSV::Physical::Sheet.parse(
      "备注,数量,备注\na,1,b\n",
      name_normalizer: :downcase_strip,
    )
    assert_equal(2, sheet.resolve(" 备注 ", occurrence: 2).index)
    assert_raises(CSV::Physical::ColumnNotFound) do
      sheet.resolve("不存在的列")
    end
    assert_raises(CSV::Physical::ColumnNotFound) do
      sheet.resolve("备注", occurrence: 9)
    end
    assert_raises(CSV::Physical::RecordNotFound) do
      sheet.record(42)
    end
  end

  def test_write_deliverable_csv_and_manifest_to_file
    sheet = CSV::Physical::Sheet.parse(@source_quoted_empty)
    target = sheet.resolve("备注", occurrence: 2)
    sheet.apply([
      [1, target, @rich_remark],
      [2, "备注#2", "二批补充短批注"],
      { record_number: 3, column: target, value: "" },
    ])

    Dir.mktmpdir do |dir|
      csv_path = File.join(dir, "remarks_backfill.csv")
      report_path = File.join(dir, "remarks_manifest.json")
      sheet.write(csv_path)

      require "json"
      File.write(report_path, JSON.pretty_generate(sheet.manifest([target])))

      assert_true(File.exist?(csv_path))
      assert_true(File.exist?(report_path))

      reloaded = CSV::Physical::Sheet.load(csv_path)
      assert_equal(3, reloaded.records.size)
      assert_equal(@rich_remark, reloaded.record(1).slot(2).value)
      assert_equal("二批补充短批注", reloaded.record(2).slot(2).value)
      assert_equal(:empty, reloaded.record(3).slot(2).state)

      manifest = JSON.parse(File.read(report_path))
      assert_equal(2, manifest["modified_physical_column"]["index"])
      assert_equal("备注#2", manifest["modified_physical_column"]["spec"])
      assert_equal([1, 2, 3], manifest["record_numbers"])
      assert_equal(3, manifest["change_count"])
    end
  end

  def test_plain_unique_column_row_usage_remains_unchanged
    row = CSV::Row.new(["Name", "Value"], ["foo", "0"])
    assert_equal("foo", row["Name"])
    assert_equal("0", row["Value"])
    assert_equal("foo", row[0])
    assert_equal("0", row[1])

    table = CSV.parse("Name,Value\nfoo,0\nbar,1\n", headers: true)
    assert_equal("foo", table.first["Name"])
    assert_equal(["foo", "bar"], table["Name"])

    duplicate = CSV.parse(@source_quoted_empty, headers: true)
    first_row = duplicate.first
    assert_equal("旧账-A-001", first_row["备注"], "plain name access keeps first-found semantics")
    assert_equal("供应方原备注一", first_row["备注", 1], "existing header+offset access still works")
    first_row["备注"] = "不得改到第二列"
    assert_equal("不得改到第二列", first_row["备注"])
    assert_equal("供应方原备注一", first_row["备注", 1])
  end

  def test_top_level_csv_physical_entry_point
    sheet = CSV.physical(@source_quoted_empty)
    assert_instance_of(CSV::Physical::Sheet, sheet)
    assert_equal(2, sheet.resolve("备注", occurrence: 2).index)

    assert_same(CSV::Physical::Sheet, CSV::Reconciliation)
    assert_same(CSV::Physical::Sheet, CSV::Backfill)
    reconciled = CSV::Reconciliation.parse(@source_quoted_empty)
    assert_equal(2, reconciled.resolve("备注", occurrence: 2).index)

    Dir.mktmpdir do |dir|
      path = File.join(dir, "remarks.csv")
      File.write(path, @source_quoted_empty)
      backfill = CSV::Backfill.load(path)
      assert_equal(3, backfill.records.size)
      assert_equal(2, backfill.resolve("备注", occurrence: 2).index)
    end
  end
end
