# frozen_string_literal: true
require 'test/unit'
require 'ostruct'
require 'yaml'
require 'psych'

# 归档核对: OpenStruct YAML 旧卷(单 table 键包裹)与现行 encode_with 的原字段取证。
#
# 术语对照:
#   写口 E = 现行 OpenStruct#encode_with, 直接逐字段写; 仅当真实字段只有 :table 一个时
#            自动补一个 legacy_support! 假条目(见 lib/ostruct.rb 的 encode_with)。
#   写口 L = 旧写口, 只发一个 table 键, 把全部真实字段包在里面(init_with 见单键 table 即解包)。
#   外部位置 = 交给 coder 的普通映射, 字符串键, 只含文本/数值/普通容器;
#              用 !!map 替换 OpenStruct tag 后按普通映射解析, 不经 init_with。
#   内部位置 = init_with 之后的 @table, 取 send(:table!), 符号键。
#   符号键即使能从普通 init_with 读出, 也只可对照, 不直接证明那条业务字段曾被真实填写。
class TC_OpenStructYamlLegacyForensics < Test::Unit::TestCase
  OSTUCT_TAG = '!ruby/object:OpenStruct'
  # 小卷条 A、B 的 coder 映射同形: table => {:count=>4}, 另有 legacy_support! => true。
  AMBIGUOUS_DOC = "--- !ruby/object:OpenStruct\n" \
                  "table:\n" \
                  "  :count: 4\n" \
                  "legacy_support!: true\n"
  # 旧写口 L 的单键 table 卷, 内裹真实字段 count。
  LEGACY_DOC = "--- !ruby/object:OpenStruct\n" \
               "table:\n" \
               "  :count: 4\n"

  def load_ostruct(yaml)
    YAML.safe_load(yaml, permitted_classes: [Symbol, OpenStruct])
  end

  # 旧包裹写口 L: 只发外层一个 table 键, real_table 为对象真实 @table 的全量。
  def dump_with_legacy_writer(real_table)
    writer = Object.new
    writer.define_singleton_method(:encode_with) do |coder|
      coder.tag = OSTUCT_TAG
      coder['table'] = real_table
    end
    YAML.dump(writer)
  end

  # 外部位置: 剥掉 OpenStruct tag, 当普通映射解析, 得到字符串键的 coder 映射。
  def external_coder_map(yaml)
    plain = yaml.sub(OSTUCT_TAG, '!!map')
    YAML.safe_load(plain, permitted_classes: [Symbol])
  end

  def test_two_known_writers_emit_distinct_shapes
    object = OpenStruct.new(count: 4)

    assert_equal "--- !ruby/object:OpenStruct\ncount: 4\n", YAML.dump(object)
    assert_equal LEGACY_DOC, dump_with_legacy_writer(object.to_h)
    assert_not_equal YAML.dump(object), dump_with_legacy_writer(object.to_h)
  end

  def test_ambiguous_doc_has_two_reproducible_original_rows
    one_field_row = OpenStruct.new(table: {count: 4})
    two_field_row = OpenStruct.new(table: {count: 4}, :legacy_support! => true)

    assert_equal 1, one_field_row.to_h.size
    assert_equal 2, two_field_row.to_h.size
    # 两条都确由现行 encode_with 写出, 且字节完全相同。
    assert_equal AMBIGUOUS_DOC, YAML.dump(one_field_row)
    assert_equal AMBIGUOUS_DOC, YAML.dump(two_field_row)
    assert_equal YAML.dump(one_field_row), YAML.dump(two_field_row)
  end

  def test_external_coder_map_uses_string_keys_and_plain_values
    coder_map = external_coder_map(AMBIGUOUS_DOC)

    assert_equal({'table' => {count: 4}, 'legacy_support!' => true}, coder_map)
    assert(coder_map.keys.all? { |key| key.is_a?(String) })
    assert_equal 2, coder_map.size
    assert_equal 4, coder_map['table'][:count]
    assert_equal true, coder_map['legacy_support!']
  end

  def test_internal_symbol_keys_are_readable_but_not_business_proof
    object = load_ostruct(AMBIGUOUS_DOC)
    internal = object.send(:table!)

    assert_equal({table: {count: 4}, legacy_support!: true}, internal)
    assert(internal.keys.all? { |key| key.is_a?(Symbol) })
    assert_respond_to(object, :legacy_support!)
    assert_equal true, object.legacy_support!
    # 同一内部形态也可由只含一个 table 字段的原行得到, 故符号键本身不构成第二字段曾填写的证据。
    single_field = OpenStruct.new(table: {count: 4})
    assert_equal internal, load_ostruct(YAML.dump(single_field)).send(:table!)
  end

  def test_legacy_single_table_doc_reopens_real_field_count
    object = load_ostruct(LEGACY_DOC)

    assert_equal({count: 4}, object.to_h)
    assert_equal 4, object.count
    assert_not_include(object.to_h.keys, :table)
    assert_not_include(object.to_h.keys, :legacy_support!)
  end

  def test_legacy_writer_round_trips_through_plain_init_with
    emitted = dump_with_legacy_writer({count: 4})

    assert_equal LEGACY_DOC, emitted
    assert_equal({count: 4}, load_ostruct(emitted).to_h)
  end

  def test_union_sign_of_three_fields_means_exactly_one_carrier
    candidates_a = [
      {table: {count: 4}},
      {table: {count: 4}, :legacy_support! => true},
    ]
    candidates_b = candidates_a.map(&:dup)
    # 联合签表示 A、B 共三个实际字段: 按真实原条计 1 + 2, 恰一条填过第二字段。
    fits = candidates_a.product(candidates_b).select { |a, b| a.size + b.size == 3 }

    assert_equal 2, fits.size
    assert(fits.all? { |a, b| [a.size, b.size].sort == [1, 2] })
    # 回单齐备前, 单凭卷上字节无法指认哪一条是双字段(两种 A 原行同字节)。
    assert_equal YAML.dump(OpenStruct.new(candidates_a[0])),
                 YAML.dump(OpenStruct.new(candidates_a[1]))
  end

  def test_proven_a_keeps_boolean_field_and_emits_with_current_writer
    proven_a = OpenStruct.new(table: {count: 4}, :legacy_support! => true)
    emitted = YAML.dump(proven_a)
    reloaded = load_ostruct(emitted)

    assert_equal AMBIGUOUS_DOC, emitted
    assert_equal proven_a.to_h, reloaded.to_h
    assert_equal true, reloaded.legacy_support!
    assert_equal({count: 4}, reloaded.table)
    assert_equal 2, external_coder_map(emitted).size
  end

  def test_b_reopens_table_only_using_legacy_wrapper_writer
    real_b = {table: {count: 4}}
    emitted = dump_with_legacy_writer(real_b)

    assert_equal "--- !ruby/object:OpenStruct\n" \
                 "table:\n" \
                 "  :table:\n" \
                 "    :count: 4\n", emitted
    reloaded = load_ostruct(emitted)

    assert_equal real_b, reloaded.to_h
    assert_equal({count: 4}, reloaded.table)
    assert_not_include(reloaded.to_h.keys, :legacy_support!)
  end

  def test_pending_strip_keeps_both_reproducible_rows
    rows = [
      OpenStruct.new(table: {count: 4}),
      OpenStruct.new(table: {count: 4}, :legacy_support! => true),
    ]

    assert(rows.all? { |row| YAML.dump(row) == AMBIGUOUS_DOC })
    assert_equal [1, 2], rows.map { |row| row.to_h.size }
  end

  def test_non_ambiguous_controls
    # marker 为 false 时形状不再与单字段原行相容。
    false_marker = OpenStruct.new(table: {count: 4}, :legacy_support! => false)
    false_doc = YAML.dump(false_marker)
    assert_include(false_doc, "legacy_support!: false")
    assert_equal false_marker.to_h, load_ostruct(false_doc).to_h

    # 单键但不叫 table: 不触发自动 marker。
    assert_not_include(YAML.dump(OpenStruct.new(count: 4)), 'legacy_support!')

    # 三键文档无法由自动 marker 产生, 外部位置即三个实际条目。
    three = OpenStruct.new(table: {count: 4}, :legacy_support! => true, x: 1)
    three_doc = YAML.dump(three)
    assert_equal 3, external_coder_map(three_doc).size
    assert_equal three.to_h, load_ostruct(three_doc).to_h
  end

  def test_repeated_a_occurrences_verify_each_against_original_strip
    proven_doc = YAML.dump(OpenStruct.new(table: {count: 4}, :legacy_support! => true))
    summary_sheet = [proven_doc, proven_doc, LEGACY_DOC]
    a_occurrences = summary_sheet.grep(proven_doc)

    assert_equal 2, a_occurrences.size
    assert(a_occurrences.all? { |doc| doc == proven_doc })
    assert(a_occurrences.all? { |doc| load_ostruct(doc).legacy_support! == true })
    # 非 A 的原条不受影响, 仍按自身原条号核对。
    assert_equal({count: 4}, load_ostruct(summary_sheet.last).to_h)
  end

  def test_supplemental_proof_updates_only_strips_sharing_original_number
    ledger = {
      'X-1' => {status: :pending, real_fields: nil},
      'Y-2' => {status: :pending, real_fields: nil},
    }
    proof = {original_number: 'X-1', real_fields: {table: {count: 4}, :legacy_support! => true}}

    ledger.each do |number, entry|
      next unless number == proof[:original_number]
      entry[:status] = :proven
      entry[:real_fields] = proof[:real_fields]
    end

    assert_equal :proven, ledger['X-1'][:status]
    assert_equal proof[:real_fields], ledger['X-1'][:real_fields]
    assert_equal :pending, ledger['Y-2'][:status]
    assert_nil ledger['Y-2'][:real_fields]
  end
end
