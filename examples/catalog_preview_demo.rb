# End-to-end scenario for the MARC catalog preview / shared-field / content-store
# requirements described in GSB1109-PERSONAL-62464.
#
# Run:
#   ruby -Ilib examples/catalog_preview_demo.rb
#
# It exits non-zero if any narrative invariant is violated.

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))

require "marc"
require "tmpdir"
require "fileutils"

class ScenarioCheck
  def initialize
    @failures = []
    @checks = 0
  end

  def check(description, condition)
    @checks += 1
    if condition
      puts "  PASS  #{description}"
    else
      @failures << description
      puts "  FAIL  #{description}"
    end
  end

  def finish
    puts
    if @failures.empty?
      puts "ALL #{@checks} CHECKS PASSED"
      exit 0
    else
      puts "#{@failures.size} OF #{@checks} CHECKS FAILED"
      @failures.each { |failure| puts "  - #{failure}" }
      exit 1
    end
  end
end

checks = ScenarioCheck.new
check = ->(description, condition) { checks.check(description, condition) }

def field(tag, text, code: "a")
  MARC::DataField.new(tag, "0", "0", [code, text])
end

# ---------------------------------------------------------------------------
# Phase 1: shared original field, reordered rows, frozen volume, tag correction
# ---------------------------------------------------------------------------
puts "Phase 1: tag/order consistency for a shared original field"

catalog = MARC::Catalog.new(name: "shared-catalog")
volume_a = MARC::Volume.new(id: "A", name: "甲册")
volume_b = MARC::Volume.new(id: "B", name: "乙册")

title_a = field("245", "甲册题名")
order_note_a = field("500", "甲册顺序备注")
shared_original = field("650", "跨册共用主题")
shared_original.uid = "shared-origin-1"
independent_same_tag = field("650", "甲册独立同标签字段")
title_b = field("245", "乙册题名")

volume_a.append(title_a)
volume_a.append(order_note_a)
volume_a.append(shared_original)
volume_a.append(independent_same_tag)
volume_b.append(title_b)
volume_b.append(shared_original)

catalog.add_volume(volume_a, id: "A", name: "甲册")
catalog.add_volume(volume_b, id: "B", name: "乙册")

# Staff adjust field order in volume A.
catalog.move_field(volume_a, order_note_a, 0)
check.call("field reorder is reflected in traversal order",
           volume_a.fields.map(&:tag).first == "500")

# The approved row order of volume A is fixed/frozen.
volume_a.fields.freeze
check.call("frozen FieldMap stays clean after freeze", volume_a.fields.clean == true)

# The shared original gets its approved label correction 650 -> 651.
catalog.correct_tag(shared_original, "651")

check.call("shared field reports under new tag in frozen volume A",
           volume_a.fields("651").size == 1 &&
             volume_a.fields("651").first.equal?(shared_original))
check.call("shared field reports under new tag in volume B",
           volume_b.fields("651").size == 1 &&
             volume_b.fields("651").first.equal?(shared_original))
check.call("old tag 650 no longer reports the shared field in A",
           volume_a.fields("650").map { |f| f.uid }.none?("shared-origin-1"))
check.call("independent same-tag field was not retagged",
           volume_a.fields("650").size == 1 &&
             volume_a.fields("650").first.equal?(independent_same_tag) &&
             volume_a.fields("650").first["a"] == "甲册独立同标签字段")
check.call("Record#[] shorthand sees corrected tag",
           volume_a["651"] && volume_a["651"]["a"] == "跨册共用主题")
check.call("frozen index remains clean after live tag correction",
           volume_a.fields.clean == true)
check.call("tag correction survives MARC binary write/read",
           MARC::Record.new_from_marc(volume_a.to_marc).fields.any? { |f| f.tag == "651" && f["a"] == "跨册共用主题" })

# Same reference appearing twice in one map is found twice.
duplicate_record = MARC::Record.new
duplicate_field = field("500", "重复引用")
duplicate_record << duplicate_field
duplicate_record << duplicate_field
check.call("same field reference twice is found at both positions",
           duplicate_record.fields("500").size == 2 &&
             duplicate_record.fields("500").all? { |f| f.equal?(duplicate_field) })

# ---------------------------------------------------------------------------
# Phase 2: multiple previews, paged old preview vs live edits, provenance
# ---------------------------------------------------------------------------
puts
puts "Phase 2: preview isolation, live corrections, replacement identity"

live = MARC::Catalog.new(name: "preview-catalog")
jia = MARC::Volume.new(id: "JIA", name: "甲册")
yi = MARC::Volume.new(id: "YI", name: "乙册")

tag_change_field = field("650", "一条稍后改签的字段")
tag_change_field.uid = "tag-edit-original"
shared_remove_original = field("500", "从甲移除仍在乙的共用件")
shared_remove_original.uid = "shared-remove-original"
replacement_new = field("500", "从甲移除仍在乙的共用件")
replacement_new.uid = nil

jia_fields = [
  field("245", "甲册标题"),
  field("500", "甲页脚注一"),
  tag_change_field,
  shared_remove_original,
  field("501", "甲册额外备注"),
  field("600", "甲册主题")
]
yi_fields = [
  field("245", "乙册标题"),
  field("500", "乙册共用件位置"),
  shared_remove_original,
  field("502", "乙册学位"),
  field("650", "乙册主题")
]
jia_fields.each { |f| jia << f }
yi_fields.each { |f| yi << f }
live.add_volume(jia, id: "JIA", name: "甲册")
live.add_volume(yi, id: "YI", name: "乙册")

initial_sequence = live.all_fields.map { |f| [f.uid || f.object_id, f.tag, f.value] }
initial_distinct_keys = live.store.size
check.call("identical shared content is one resident copy in live store",
           initial_distinct_keys == live.all_fields.map { |f| live.store.key_for(f) }.uniq.size)

# Editor keeps an older preview and starts paging through it.
old_preview = live.preview
check.call("preview captures every occurrence in original order",
           old_preview.fields.size == jia_fields.size + yi_fields.size)
check.call("every unchanged content is pinned once per preview owner (single copy)",
           old_preview.content_keys.size == initial_distinct_keys)
check.call("all initial entries have catalog+preview refcount 2",
           live.store.contents.all? { |entry| entry["refcount"] == 2 })

pager = old_preview.pager(page_size: 2)
first_pages = []
half_pages = pager.page_count / 2
half_pages.times { first_pages << pager.next_page }
check.call("old preview pager reaches about halfway",
           pager.page_number == half_pages && !pager.finished?)
read_half = first_pages.flat_map(&:fields).map { |f| [f.uid, f.tag, f.value] }

# Cataloger keeps editing the current catalog while the old preview is open.
live.correct_tag(tag_change_field, "651")
replaced = live.replace_field(jia, shared_remove_original, replacement_new)

check.call("tag change is visible in live catalog under new tag",
           live.fields_for_tag("651").any? { |f| f.uid == "tag-edit-original" })
check.call("old tag query no longer returns the changed field live",
           live.fields_for_tag("650").none? { |f| f.uid == "tag-edit-original" })
check.call("original shared field is still referenced by volume Yi",
           yi.fields("500").any? { |f| f.equal?(shared_remove_original) })
check.call("volume Jia now references the new replacement object",
           jia.fields("500").any? { |f| f.equal?(replacement_new) })
check.call("replacement and original have distinct uids",
           replaced.uid != shared_remove_original.uid && replaced.uid == live.find_field(replaced.uid).uid)
check.call("equal-content new item and original are distinct identities",
           !replacement_new.equal?(shared_remove_original) &&
             replacement_new == shared_remove_original)

# Finish reading the old preview in its original order.
remaining_pages = []
while (page = pager.next_page)
  remaining_pages << page
end
old_preview_sequence = old_preview.fields.map { |f| [f.uid, f.tag, f.value] }
check.call("old preview reads to the end in the original order and state",
           old_preview_sequence == initial_sequence)
check.call("half-read prefix of old preview still matches original",
           read_half == initial_sequence.first(read_half.size))
old_jia_shared_occurrence = old_preview.occurrences.find do |occurrence|
  occurrence.origin_uid == "shared-remove-original" && occurrence.volume_index == 0
end
old_shared_in_preview = old_preview.materialize(old_jia_shared_occurrence)
check.call("old preview still shows the shared original at its old Jia row position",
           old_shared_in_preview.tag == "500" &&
             old_preview.source_for(old_shared_in_preview).field_index == 3 &&
             old_jia_shared_occurrence.key == live.store.key_for(shared_remove_original))
check.call("old preview did not pick up the live tag correction",
           old_preview.fields.any? { |f| f.uid == "tag-edit-original" && f.tag == "650" })
check.call("old preview does not contain the replacement identity",
           old_preview.fields.none? { |f| f.uid == replaced.uid })

# The newest preview sees the actual corrections.
new_preview = live.preview
new_tag_field = new_preview.fields.find { |f| f.uid == "tag-edit-original" }
check.call("newest preview sees the corrected tag",
           new_tag_field&.tag == "651")
new_jia_replacement = new_preview.fields.find { |f| f.uid == replaced.uid }
new_yi_original = new_preview.fields.find { |f| f.uid == "shared-remove-original" }
check.call("newest preview sees the replacement in Jia",
           new_jia_replacement && new_jia_replacement.source.kind == "replacement" &&
             new_jia_replacement.source.replaced_uid == "shared-remove-original")
check.call("newest preview sees the original still in Yi with its own source",
           new_yi_original && new_yi_original.source.kind == "marc-field" &&
             new_yi_original.source.volume_id == "YI")
check.call("new and original are not cross-wired in preview sources",
           new_jia_replacement.source.volume_id == "JIA" &&
             new_yi_original.source.volume_id == "YI" &&
             new_jia_replacement.source.field_index == 3 &&
             new_yi_original.source.field_index == 2)
check.call("preview fields expose physical source descriptors",
           new_preview.sources.all? { |source| source.is_a?(MARC::Source) && !source.to_s.empty? })

# Store accounting for the version that only the old preview needs (old tag state).
old_tag_content_key = old_preview.occurrences.find { |o| o.origin_uid == "tag-edit-original" }.key
new_tag_content_key = new_preview.occurrences.find { |o| o.origin_uid == "tag-edit-original" }.key
shared_key = live.store.key_for(shared_remove_original)
check.call("old tag version content is retained while old preview is open",
           !live.store.entry(old_tag_content_key).nil? &&
             live.store.refcount(old_tag_content_key) == 1)
check.call("new tag version is resident and pinned by live + newest preview",
           !live.store.entry(new_tag_content_key).nil? &&
             live.store.refcount(new_tag_content_key) == 2)
check.call("shared content is one resident copy with live + old + newest pins",
           live.store.keys.count(shared_key) == 1 &&
             live.store.refcount(shared_key) == 3)
check.call("store integrity holds with two previews open",
           live.verify_store! == true)

# Additional active previews share the same resident content copies.
extra_preview_1 = live.preview
extra_preview_2 = live.preview
check.call("many active previews still share one content copy",
           live.store.keys.count(shared_key) == 1)
check.call("refcount tracks live + every active preview for shared content",
           live.store.refcount(shared_key) == 5)
check.call("extra previews also pin the new tag version",
           live.store.refcount(new_tag_content_key) == 4)
check.call("store integrity holds with all previews open",
           live.verify_store! == true)

# Closing the last old preview releases its version-unique content.
old_preview.close
check.call("old preview marked closed", old_preview.closed?)
check.call("version-unique old-tag content released after last old preview closes",
           live.store.entry(old_tag_content_key).nil?)
check.call("shared content remains resident (other owners still pin it)",
           !live.store.entry(shared_key).nil?)
check.call("shared content refcount dropped by one after old preview close",
           live.store.refcount(shared_key) == 4)
check.call("store integrity holds after preview close/GC",
           live.verify_store! == true)

extra_preview_1.close
extra_preview_2.close
new_preview.close
check.call("after all previews close only live content copies remain",
           live.store.size == live.all_fields.map { |f| live.store.key_for(f) }.uniq.size)
check.call("all remaining entries have refcount 1 (live owner)",
           live.store.entries.all? { |entry| entry.refcount == 1 })
live.verify_store!

# ---------------------------------------------------------------------------
# Phase 3: physical source traceability from preview and written/re-read catalog
# ---------------------------------------------------------------------------
puts
puts "Phase 3: provenance survives catalog write and re-read"

tmp_dir = Dir.mktmpdir("marc-catalog-demo-")
json_path = File.join(tmp_dir, "catalog.json")
marc_path = File.join(tmp_dir, "catalog.mrc")

live.save_json(json_path)
reread_json = MARC::Catalog.load_json(json_path)
check.call("JSON catalog round-trips volume count", reread_json.volumes.size == 2)
reread_replacement = reread_json.find_field(replaced.uid)
reread_original = reread_json.find_field("shared-remove-original")
check.call("JSON re-read keeps replacement identity",
           reread_replacement && reread_replacement.source.kind == "replacement" &&
             reread_replacement.source.replaced_uid == "shared-remove-original")
check.call("JSON re-read keeps original identity and Yi source",
           reread_original && reread_original.source.volume_id == "YI" &&
             reread_original["a"] == "从甲移除仍在乙的共用件")
check.call("JSON re-read answers tag queries consistently",
           reread_json.fields_for_tag("651").any? { |f| f.uid == "tag-edit-original" })
check.call("JSON re-read store deduplicates equal content again",
           reread_json.store.size == reread_json.all_fields.map { |f| reread_json.store.key_for(f) }.uniq.size)
reread_json.verify_store!

live.write_marc(marc_path)
reread_marc = MARC::Catalog.from_marc(marc_path)
source_field = reread_marc.fields_for_tag("651").first
source_descriptor = reread_marc.field_source(source_field)
check.call("MARC write/re-read yields physical source for corrected field",
           source_descriptor.is_a?(MARC::Source) &&
             source_descriptor.path == marc_path &&
             source_descriptor.field_index.is_a?(Integer))
reread_shared = reread_marc.fields_for_tag("500").map { |f| f.value }
check.call("MARC write/re-read preserves the shared 500 content",
           reread_shared.include?("从甲移除仍在乙的共用件"))
reread_marc.verify_store!

# Catalog.open dispatches by extension.
check.call("Catalog.open reads JSON bundle", MARC::Catalog.open(json_path).volumes.size == 2)
check.call("Catalog.open reads MARC binary", MARC::Catalog.open(marc_path).volumes.size == 2)

FileUtils.remove_entry(tmp_dir)

checks.finish
