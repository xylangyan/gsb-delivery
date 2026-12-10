require "spec_helper"
require "tmpdir"
require "fileutils"

RSpec.describe "MARC catalog shared fields, previews and content store" do
  def df(tag, text, code: "a")
    MARC::DataField.new(tag, "0", "0", [code, text])
  end

  def shared_catalog
    catalog = MARC::Catalog.new
    a = MARC::Volume.new(id: "A", name: "甲册")
    b = MARC::Volume.new(id: "B", name: "乙册")
    title_a = df("245", "甲题名")
    note = df("500", "顺序备注")
    shared = df("650", "共用主题")
    shared.uid = "shared-1"
    independent = df("650", "独立同标签")
    a.append(title_a)
    a.append(note)
    a.append(shared)
    a.append(independent)
    b.append(df("245", "乙题名"))
    b.append(shared)
    catalog.add_volume(a, id: "A", name: "甲册")
    catalog.add_volume(b, id: "B", name: "乙册")
    { catalog: catalog, a: a, b: b, shared: shared, independent: independent, note: note }
  end

  describe "tag/index consistency" do
    it "relabels a shared original through every referencing index" do
      setup = shared_catalog
      setup[:a].fields("650")
      setup[:catalog].correct_tag(setup[:shared], "651")

      expect(setup[:a].fields("651").first).to be(setup[:shared])
      expect(setup[:b].fields("651").first).to be(setup[:shared])
      expect(setup[:a].fields("650")).to eq([setup[:independent]])
      expect(setup[:b]["650"]).to be_nil
    end

    it "updates a frozen-order map index in place without rebuilding" do
      setup = shared_catalog
      setup[:a].freeze_order
      before = setup[:a].fields.reindex_count
      setup[:catalog].correct_tag(setup[:shared], "651")

      expect(setup[:a].fields).to be_frozen
      expect(setup[:a].fields.clean).to be(true)
      expect(setup[:a].fields.reindex_count).to eq(before)
      expect(setup[:a].fields.tags["651"]).to eq([2])
      expect(setup[:a].fields.tags["650"]).to eq([3])
    end

    it "finds the same reference twice when appended twice" do
      record = MARC::Record.new
      field = df("500", "重复")
      record << field
      record << field
      expect(record.fields("500").size).to eq(2)

      record.fields.freeze
      field.tag = "501"
      expect(record.fields("501").size).to eq(2)
    end

    it "follows reordered rows" do
      setup = shared_catalog
      setup[:catalog].move_field(setup[:a], setup[:note], 0)
      expect(setup[:a].fields.map(&:tag)).to eq(%w[500 245 650 650])
    end

    it "coerces integer tag queries" do
      record = MARC::Record.new
      record << df("245", "数字")
      expect(record[245]["a"]).to eq("数字")
      expect(record.fields(245).size).to eq(1)
    end

    it "keeps MARC write/read consistent after relabel" do
      setup = shared_catalog
      setup[:catalog].correct_tag(setup[:shared], "651")
      reread = MARC::Record.new_from_marc(setup[:a].to_marc)
      expect(reread.fields.any? { |f| f.tag == "651" && f["a"] == "共用主题" }).to be(true)
    end

    it "supports propose/approve corrections" do
      setup = shared_catalog
      correction = setup[:catalog].propose_tag_change(setup[:shared], "651")
      expect(setup[:shared].tag).to eq("650")
      setup[:catalog].approve_tag_change(correction)
      expect(setup[:shared].tag).to eq("651")
    end
  end

  describe "preview isolation and identity" do
    let(:scenario) do
      catalog = MARC::Catalog.new
      jia = MARC::Volume.new(id: "JIA", name: "甲册")
      yi = MARC::Volume.new(id: "YI", name: "乙册")
      edited = df("650", "改签字段")
      original = df("500", "移除仍在乙")
      replacement = df("500", "移除仍在乙")
      jia_fields = [df("245", "甲标题"), df("500", "甲脚注"), edited,
                    original, df("501", "甲备注"), df("600", "甲主题")]
      yi_fields = [df("245", "乙标题"), df("500", "乙脚注"), original,
                   df("502", "乙学位"), df("650", "乙主题")]
      jia_fields.each { |f| jia << f }
      yi_fields.each { |f| yi << f }
      catalog.add_volume(jia, id: "JIA", name: "甲册")
      catalog.add_volume(yi, id: "YI", name: "乙册")
      original.uid = "original-x"
      edited.uid = "edit-x"
      { catalog: catalog, jia: jia, yi: yi, edited: edited, original: original, replacement: replacement }
    end

    it "lets an old paged preview finish in original order after live edits" do
      s = scenario
      old_preview = s[:catalog].preview
      pager = old_preview.pager(page_size: 2)
      half = pager.page_count / 2
      half.times { pager.next_page }
      original_sequence = s[:catalog].all_fields.map { |f| [f.uid, f.tag, f.value] }

      s[:catalog].correct_tag(s[:edited], "651")
      s[:catalog].replace_field(s[:jia], s[:original], s[:replacement])
      pager.each_page {}

      expect(old_preview.fields.map { |f| [f.uid, f.tag, f.value] }).to eq(original_sequence)
      old_edit = old_preview.fields.find { |f| f.uid == "edit-x" }
      expect(old_edit.tag).to eq("650")
      expect(old_preview.fields.none? { |f| f.uid == s[:replacement].uid }).to be(true)
    end

    it "shows actual corrections in the newest preview with non-cross-wired sources" do
      s = scenario
      old_preview = s[:catalog].preview
      s[:catalog].correct_tag(s[:edited], "651")
      s[:catalog].replace_field(s[:jia], s[:original], s[:replacement])
      newest = s[:catalog].preview

      expect(newest.fields.find { |f| f.uid == "edit-x" }.tag).to eq("651")
      jia_occ = newest.occurrences.find { |o| o.origin_uid == s[:replacement].uid }
      yi_occ = newest.occurrences.find { |o| o.origin_uid == "original-x" && o.volume_index == 1 }
      expect(jia_occ.source.volume_id).to eq("JIA")
      expect(jia_occ.source.kind).to eq("replacement")
      expect(jia_occ.source.replaced_uid).to eq("original-x")
      expect(yi_occ.source.volume_id).to eq("YI")
      expect(yi_occ.source.field_index).to eq(2)
      expect(s[:yi].fields("500").find { |f| f.equal?(s[:original]) }).to be(s[:original])
      expect(s[:jia].fields("500").any? { |f| f.equal?(s[:replacement]) }).to be(true)
      old_preview.close
    end

    it "pages deterministically" do
      s = scenario
      preview = s[:catalog].preview
      pages = preview.pager(page_size: 3).each_page.to_a
      expect(pages.map(&:size)).to eq([3, 3, 3, 2])
      expect(preview.page(1, page_size: 3).fields.size).to eq(3)
    end
  end

  describe "content store reference counting" do
    it "keeps one copy for unchanged content across many previews" do
      catalog = MARC::Catalog.new
      volume = MARC::Volume.new(id: "A")
      field = df("500", "一份内容")
      volume << field
      catalog.add_volume(volume, id: "A")
      previews = 4.times.map { catalog.preview }
      key = catalog.store.key_for(field)

      expect(catalog.store.size).to eq(1)
      expect(catalog.store.refcount(key)).to eq(5)
      previews.each(&:close)
      expect(catalog.store.refcount(key)).to eq(1)
      catalog.verify_store!
    end

    it "retains version-specific copies until the last old preview closes" do
      catalog = MARC::Catalog.new
      a = MARC::Volume.new(id: "A")
      b = MARC::Volume.new(id: "B")
      edited = df("650", "改签")
      stable = df("500", "稳定")
      a << edited
      a << stable
      b << stable
      catalog.add_volume(a, id: "A")
      catalog.add_volume(b, id: "B")

      p1 = catalog.preview
      p2 = catalog.preview
      old_key = p1.occurrences.find { |o| o.tag == "650" }.key
      catalog.correct_tag(edited, "651")
      new_key = catalog.store.key_for(edited)

      expect(catalog.store.refcount(old_key)).to eq(2)
      expect(catalog.store.refcount(new_key)).to eq(1)
      p1.close
      expect(catalog.store.entry(old_key)).not_to be_nil
      p2.close
      expect(catalog.store.entry(old_key)).to be_nil
      expect(catalog.store.entry(new_key)).not_to be_nil
      catalog.verify_store!
    end
  end

  describe "persistence and physical source tracing" do
    it "round-trips catalog JSON with identity and per-occurrence sources" do
      setup = shared_catalog
      setup[:catalog].correct_tag(setup[:shared], "651")
      Dir.mktmpdir do |dir|
        path = File.join(dir, "catalog.json")
        setup[:catalog].save_json(path)
        reread = MARC::Catalog.load_json(path)
        field = reread.find_field("shared-1")
        expect(field.tag).to eq("651")
        expect(field.source.volume_id).to eq("A")
        expect(field.source.field_index).to eq(2)
        expect(reread.fields_for_tag("651").size).to eq(2) # shared by A and B
        yi_shared = reread.volume_by_id("B").fields("651").first
        expect(yi_shared.source.volume_id).to eq("B")
        expect(yi_shared.source.field_index).to eq(1)
        reread.verify_store!
        expect(MARC::Catalog.open(path).volumes.size).to eq(2)
      end
    end

    it "annotates MARC re-reads with physical sources" do
      catalog = MARC::Catalog.new
      volume = MARC::Volume.new(id: "0")
      field = df("245", "物理来源")
      volume << field
      catalog.add_volume(volume)
      Dir.mktmpdir do |dir|
        path = File.join(dir, "catalog.mrc")
        catalog.write_marc(path)
        reread = MARC::Catalog.from_marc(path)
        source = reread.field_source(reread.fields_for_tag("245").first)
        expect(source.path).to eq(path)
        expect(source.record_index).to eq(0)
        expect(source.field_index).to eq(0)
      end
    end
  end

  describe "scale" do
    it "handles a ten-thousand-field catalog with stable index response" do
      catalog = MARC::Catalog.new
      volume = MARC::Volume.new(id: "BIG")
      shared = df("650", "共享")
      volume << shared
      9999.times { |i| volume << df(format("5%02d", i % 100), "行-#{i}") }
      catalog.add_volume(volume, id: "BIG")
      map = volume.fields
      100.times { |i| catalog.fields_for_tag(format("5%02d", i)) }
      3.times { catalog.preview }
      before = map.reindex_count
      catalog.correct_tag(shared, "651")
      1000.times { |i| catalog.fields_for_tag(format("5%02d", i % 100)) }
      expect(map.reindex_count).to eq(before)
      expect(catalog.fields_for_tag("651").size).to eq(1)
      catalog.verify_store!
    end
  end
end
