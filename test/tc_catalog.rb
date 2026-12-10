require "test/unit"
require "marc"
require "tmpdir"
require "fileutils"
require "stringio"

class TestCatalog < Test::Unit::TestCase
  def data_field(tag, text, code: "a")
    MARC::DataField.new(tag, "0", "0", [code, text])
  end

  def build_shared_catalog
    catalog = MARC::Catalog.new(name: "shared")
    volume_a = MARC::Volume.new(id: "A", name: "甲册")
    volume_b = MARC::Volume.new(id: "B", name: "乙册")

    title_a = data_field("245", "甲册题名")
    order_note = data_field("500", "甲册顺序备注")
    shared = data_field("650", "跨册共用主题")
    shared.uid = "shared-origin-1"
    independent = data_field("650", "甲册独立同标签字段")
    title_b = data_field("245", "乙册题名")

    volume_a.append(title_a)
    volume_a.append(order_note)
    volume_a.append(shared)
    volume_a.append(independent)
    volume_b.append(title_b)
    volume_b.append(shared)

    catalog.add_volume(volume_a, id: "A", name: "甲册")
    catalog.add_volume(volume_b, id: "B", name: "乙册")
    { catalog: catalog, a: volume_a, b: volume_b, shared: shared, independent: independent, order_note: order_note }
  end

  def test_tag_change_keeps_string_index_consistent
    setup = build_shared_catalog
    catalog = setup[:catalog]
    setup[:a].fields("650") # warm the index
    setup[:b].fields("650")

    catalog.correct_tag(setup[:shared], "651")

    assert_equal 1, setup[:a].fields("651").size
    assert_same setup[:shared], setup[:a].fields("651").first
    assert_equal 1, setup[:b].fields("651").size
    assert_same setup[:shared], setup[:b].fields("651").first
    assert_equal [setup[:independent]], setup[:a].fields("650")
    assert_nil setup[:b]["650"]
    assert_equal "651", setup[:a]["651"].tag
  end

  def test_tag_change_updates_frozen_order_index_in_place
    setup = build_shared_catalog
    setup[:a].freeze_order
    assert setup[:a].fields.clean
    reindex_before = setup[:a].fields.reindex_count

    catalog = setup[:catalog]
    catalog.correct_tag(setup[:shared], "651")

    assert setup[:a].fields.frozen?
    assert setup[:a].fields.clean, "in-place index update keeps map clean"
    assert_equal reindex_before, setup[:a].fields.reindex_count, "relabel must not rebuild the index"
    assert_equal [3], setup[:a].fields.tags["650"]
    assert_equal [2], setup[:a].fields.tags["651"]
    assert_same setup[:shared], setup[:a].fields("651").first
  end

  def test_reorder_then_traversal_follows_new_order
    setup = build_shared_catalog
    setup[:catalog].move_field(setup[:a], setup[:order_note], 0)
    assert_equal %w[500 245 650 650], setup[:a].fields.map(&:tag)

    setup[:a].fields.reindex
    tags_seen = []
    setup[:a].each_by_tag("500") { |field| tags_seen << field }
    assert_equal [setup[:order_note]], tags_seen
  end

  def test_duplicate_same_reference_is_found_at_both_positions
    record = MARC::Record.new
    field = data_field("500", "重复引用")
    record << field
    record << field

    matches = record.fields("500")
    assert_equal 2, matches.size
    assert matches.all? { |candidate| candidate.equal?(field) }

    record.fields.freeze
    field.tag = "501"
    assert_equal 2, record.fields("501").size
    assert_equal 0, record.fields("500").size
  end

  def test_direct_fieldmap_mutation_dirties_index
    map = MARC::FieldMap.new
    map.reindex
    assert map.clean

    map.push(data_field("500", "直接加入"))
    assert !map.clean

    record = MARC::Record.new
    record.fields.push(data_field("500", "直接加入"))
    assert_equal 1, record.fields("500").size
  end

  def test_integer_tag_filter_coercion
    record = MARC::Record.new
    record << data_field("245", "数字标签")
    assert_equal "245", record["245"].tag
    assert_equal "数字标签", record[245]["a"]
    assert_equal 1, record.fields(245).size
  end

  def test_relabel_survives_marc_roundtrip
    setup = build_shared_catalog
    setup[:catalog].correct_tag(setup[:shared], "651")
    raw = setup[:a].to_marc
    reread = MARC::Record.new_from_marc(raw)
    assert reread.fields.any? { |field| field.tag == "651" && field["a"] == "跨册共用主题" }
    assert !reread.fields.any? { |field| field.tag == "650" && field["a"] == "跨册共用主题" }
  end

  def test_propose_and_approve_tag_correction
    setup = build_shared_catalog
    correction = setup[:catalog].propose_tag_change(setup[:shared], "651")
    assert correction.proposed?
    assert_equal "650", setup[:shared].tag

    setup[:catalog].approve_tag_change(correction)
    assert correction.applied?
    assert_equal "651", setup[:shared].tag
    assert_equal 1, setup[:b].fields("651").size
  end

  def test_catalog_deduplicates_content_across_volumes
    catalog = MARC::Catalog.new
    a = MARC::Volume.new(id: "A")
    b = MARC::Volume.new(id: "B")
    shared = data_field("500", "同一份原字段内容")
    a << shared
    b << shared
    catalog.add_volume(a, id: "A")
    catalog.add_volume(b, id: "B")

    distinct = catalog.all_fields.map { |field| catalog.store.key_for(field) }.uniq.size
    assert_equal 1, distinct
    assert_equal 1, catalog.store.size
    assert_equal 1, catalog.store.refcount(catalog.store.keys.first) # live catalog owner only
  end

  def test_old_preview_isolates_paged_reading_from_live_edits
    catalog = MARC::Catalog.new
    jia = MARC::Volume.new(id: "JIA", name: "甲册")
    yi = MARC::Volume.new(id: "YI", name: "乙册")

    edit_field = data_field("650", "稍后改签")
    original = data_field("500", "甲移除乙保留")
    replacement = data_field("500", "甲移除乙保留")

    jia_fields = [data_field("245", "甲标题"), data_field("500", "甲脚注"),
                  edit_field, original, data_field("501", "甲备注"), data_field("600", "甲主题")]
    yi_fields = [data_field("245", "乙标题"), data_field("500", "乙脚注"),
                 original, data_field("502", "乙学位"), data_field("650", "乙主题")]
    jia_fields.each { |f| jia << f }
    yi_fields.each { |f| yi << f }
    catalog.add_volume(jia, id: "JIA", name: "甲册")
    catalog.add_volume(yi, id: "YI", name: "乙册")

    original.uid = "original-x"
    edit_field.uid = "edit-x"

    old_preview = catalog.preview
    pager = old_preview.pager(page_size: 2)
    half = pager.page_count / 2
    half.times { pager.next_page }
    assert_equal half, pager.page_number
    assert !pager.finished?

    prefix = old_preview.fields.first(half * 2).map { |f| [f.uid, f.tag, f.value] }
    original_sequence = catalog.all_fields.map { |f| [f.uid, f.tag, f.value] }

    catalog.correct_tag(edit_field, "651")
    catalog.replace_field(jia, original, replacement)

    while pager.next_page
      # drain the old cursor
    end

    old_sequence = old_preview.fields.map { |f| [f.uid, f.tag, f.value] }
    assert_equal original_sequence, old_sequence
    assert_equal prefix, original_sequence.first(prefix.size)

    old_edit = old_preview.fields.find { |f| f.uid == "edit-x" }
    assert_equal "650", old_edit.tag
    assert old_preview.fields.none? { |f| f.uid == replacement.uid }

    assert_same original, yi.fields("500").find { |f| f.equal?(original) }
    assert_same replacement, jia.fields("500").find { |f| f.equal?(replacement) }
  end

  def test_newest_preview_sees_corrections_and_separates_identities
    catalog = MARC::Catalog.new
    jia = MARC::Volume.new(id: "JIA", name: "甲册")
    yi = MARC::Volume.new(id: "YI", name: "乙册")
    edit_field = data_field("650", "改签字段")
    original = data_field("500", "共用件")
    replacement = data_field("500", "共用件")
    [data_field("245", "甲"), edit_field, original].each { |f| jia << f }
    [data_field("245", "乙"), original].each { |f| yi << f }
    catalog.add_volume(jia, id: "JIA")
    catalog.add_volume(yi, id: "YI")
    original.uid = "original-x"
    edit_field.uid = "edit-x"

    old_preview = catalog.preview
    catalog.correct_tag(edit_field, "651")
    catalog.replace_field(jia, original, replacement)
    new_preview = catalog.preview

    assert_equal "651", new_preview.fields.find { |f| f.uid == "edit-x" }.tag

    jia_new = new_preview.occurrences.find { |o| o.origin_uid == replacement.uid }
    yi_original = new_preview.occurrences.find { |o| o.origin_uid == "original-x" && o.volume_index == 1 }

    assert_equal "JIA", jia_new.source.volume_id
    assert_equal 2, jia_new.position
    assert_equal "replacement", jia_new.source.kind
    assert_equal "original-x", jia_new.source.replaced_uid

    assert_equal "YI", yi_original.source.volume_id
    assert_equal 1, yi_original.position
    assert_equal "marc-field", yi_original.source.kind

    old_jia_original = old_preview.occurrences.find do |o|
      o.origin_uid == "original-x" && o.volume_index == 0
    end
    assert_equal "JIA", old_jia_original.source.volume_id
    assert_equal 2, old_jia_original.source.field_index
  end

  def test_store_refcount_deduplication_and_gc_across_preview_rotation
    catalog = MARC::Catalog.new
    a = MARC::Volume.new(id: "A")
    b = MARC::Volume.new(id: "B")
    changed = data_field("650", "会改签的字段")
    stable = data_field("500", "稳定共用内容")
    a << changed
    a << stable
    b << stable
    catalog.add_volume(a, id: "A")
    catalog.add_volume(b, id: "B")

    p1 = catalog.preview
    p2 = catalog.preview
    stable_key = catalog.store.key_for(stable)
    old_tag_key = p1.occurrences.find { |o| o.origin_uid == changed.uid || o.tag == "650" }.key

    assert_equal 1, catalog.store.keys.count(stable_key)
    assert_equal 3, catalog.store.refcount(stable_key) # catalog + p1 + p2

    catalog.correct_tag(changed, "651")
    new_tag_key = catalog.store.key_for(changed)
    assert catalog.store.entry(old_tag_key)
    assert_equal 2, catalog.store.refcount(old_tag_key) # p1 and p2 pre-date the edit
    assert_equal 1, catalog.store.refcount(new_tag_key) # live catalog only so far

    p1.close
    assert catalog.store.entry(old_tag_key) # p2 still pins it
    p2.close
    assert_nil catalog.store.entry(old_tag_key) # last old preview closed -> released
    assert catalog.store.entry(new_tag_key)
    assert_equal 1, catalog.store.refcount(new_tag_key) # live catalog only
    catalog.verify_store!
  end

  def test_multiple_active_previews_share_one_content_copy
    catalog = MARC::Catalog.new
    record = MARC::Volume.new(id: "A")
    field = data_field("500", "无论多少预览都只存一份")
    record << field
    catalog.add_volume(record, id: "A")

    previews = 5.times.map { catalog.preview }
    key = catalog.store.key_for(field)
    assert_equal 1, catalog.store.size
    assert_equal 6, catalog.store.refcount(key) # live + 5 previews

    previews.each(&:close)
    assert_equal 1, catalog.store.size
    assert_equal 1, catalog.store.refcount(key)
    catalog.verify_store!
  end

  def test_preview_paging_api
    catalog = MARC::Catalog.new
    record = MARC::Volume.new(id: "A")
    5.times { |i| record << data_field("500", "row-#{i}") }
    catalog.add_volume(record, id: "A")

    preview = catalog.preview
    pager = preview.pager(page_size: 2)
    pages = pager.each_page.to_a
    assert_equal 3, pages.size
    assert_equal [0, 2, 4], pages.map(&:offset)
    assert_equal [2, 2, 1], pages.map(&:size)
    assert_equal "row-0", pages.first.fields.first["a"]
    assert_equal "row-4", pages.last.fields.last["a"]

    assert_equal "row-1", preview.page(1, page_size: 2).fields.last["a"]
    assert_nil preview.page(9, page_size: 2)
  end

  def test_json_catalog_roundtrip_preserves_identity_and_sources
    setup = build_shared_catalog
    setup[:catalog].correct_tag(setup[:shared], "651")

    Dir.mktmpdir do |dir|
      path = File.join(dir, "catalog.json")
      setup[:catalog].save_json(path)
      reread = MARC::Catalog.load_json(path)

      assert_equal 2, reread.volumes.size
      shared_reread = reread.find_field("shared-origin-1")
      assert_equal "651", shared_reread.tag
      assert_equal "A", shared_reread.source.volume_id
      assert_equal 2, shared_reread.source.field_index
      assert_equal "跨册共用主题", shared_reread["a"]
      reread.verify_store!

      assert_equal 2, MARC::Catalog.open(path).volumes.size
    end
  end

  def test_marc_roundtrip_attaches_physical_sources
    catalog = MARC::Catalog.new
    record = MARC::Volume.new(id: "0", name: "record-0")
    field = data_field("245", "写出再读")
    record << field
    catalog.add_volume(record)

    Dir.mktmpdir do |dir|
      path = File.join(dir, "catalog.mrc")
      catalog.write_marc(path)
      reread = MARC::Catalog.from_marc(path)
      source_field = reread.fields_for_tag("245").first
      source = reread.field_source(source_field)
      assert_equal path, source.path
      assert_equal 0, source.record_index
      assert_equal 0, source.field_index
      assert_equal "写出再读", source_field["a"]
      assert_equal 1, reread.volumes.size
    end
  end

  def test_catalog_json_and_marc_dispatch
    catalog = MARC::Catalog.new
    record = MARC::Volume.new(id: "A")
    record << data_field("245", "dispatch")
    catalog.add_volume(record, id: "A")

    Dir.mktmpdir do |dir|
      json_path = File.join(dir, "c.json")
      marc_path = File.join(dir, "c.mrc")
      catalog.write(json_path)
      catalog.write(marc_path)
      assert_equal 1, MARC::Catalog.open(json_path).volumes.size
      assert_equal 1, MARC::Catalog.open(marc_path).volumes.size
      assert_equal 1, MARC::Catalog.read(json_path).volumes.size
    end
  end

  def test_store_reports_alive_contents
    store = MARC::FieldStore.new
    field = data_field("500", "存活内容")
    key = store.acquire(field, :owner_one)
    report = store.contents
    assert_equal 1, report.size
    assert_equal key, report.first["key"]
    assert_equal 1, report.first["refcount"]
    assert_equal 1, store.stats[:copies]

    store.acquire(field, :owner_two)
    assert_equal 1, store.size
    assert_equal 2, store.refcount(key)

    store.release_owner(:owner_one)
    assert_equal 1, store.size
    store.release_owner(:owner_two)
    assert_equal 0, store.size
    store.check!
  end

  def test_ten_thousand_row_catalog_edit_rotation_and_query_response
    catalog = MARC::Catalog.new
    volume = MARC::Volume.new(id: "BIG", name: "万行册")
    shared = data_field("650", "万行中的共享原件")
    volume << shared
    9999.times do |i|
      tag = format("5%02d", i % 100)
      volume << data_field(tag, "行内容-#{i}")
    end
    catalog.add_volume(volume, id: "BIG", name: "万行册")

    assert_equal 10_000, volume.fields.size
    assert_equal 10_000, catalog.all_fields.size

    map = volume.fields
    catalog.fields_for_tag("500") # warm every index lazily via queries
    100.times { |tag_index| catalog.fields_for_tag(format("5%02d", tag_index)) }

    previews = 3.times.map { catalog.preview }
    assert_equal 10_000, catalog.store.size # every field state unique here
    catalog.verify_store!

    reindex_before = map.reindex_count
    catalog.correct_tag(shared, "651")

    1000.times do |i|
      catalog.fields_for_tag(format("5%02d", i % 100))
    end
    assert_equal reindex_before, map.reindex_count,
                 "repeated unaffected-tag queries must not trigger full reindex"
    assert_equal 1, catalog.fields_for_tag("651").size
    assert_equal 0, catalog.fields_for_tag("650").select { |f| f.equal?(shared) }.size

    previews.first.close
    rotated = catalog.preview
    catalog.verify_store!

    Dir.mktmpdir do |dir|
      path = File.join(dir, "big.json")
      start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      catalog.save_json(path)
      reread = MARC::Catalog.load_json(path)
      elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - start
      assert elapsed < 30, "10k catalog JSON round-trip too slow: #{elapsed}s"
      assert_equal 10_000, reread.all_fields.size
      assert reread.fields_for_tag("651").any? { |f| f["a"] == "万行中的共享原件" }
      reread.verify_store!
    end

    previews[1..].each(&:close)
    rotated.close
  end
end
