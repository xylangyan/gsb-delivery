# Scale and liveness check for the MARC catalog preview/store machinery.
#
# Builds a 10,000-field catalog with a shared original, rotates several
# previews while editing, verifies store liveness/refcounts and read-back,
# and checks that repeated queries on unaffected tags stay index-driven.
#
# Run: ruby -Ilib examples/catalog_scale_check.rb

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))

require "marc"
require "tmpdir"
require "fileutils"

def timed(label)
  start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
  result = yield
  elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - start
  puts format("  %-46s %8.3fs", label, elapsed)
  result
end

def field(tag, text)
  MARC::DataField.new(tag, "0", "0", ["a", text])
end

puts "Building a 10,000-field catalog (two volumes, one shared original)..."
catalog = MARC::Catalog.new(name: "ten-thousand")
jia = MARC::Volume.new(id: "JIA", name: "甲册")
yi = MARC::Volume.new(id: "YI", name: "乙册")
shared = field("650", "跨册共享原件")
shared.uid = "shared-scale-1"

timed("append 10,000 field occurrences") do
  jia << shared
  4999.times { |i| jia << field(format("5%02d", i % 100), "甲-行-#{i}") }
  yi << shared
  4999.times { |i| yi << field(format("5%02d", i % 100), "乙-行-#{i}") }
  catalog.add_volume(jia, id: "JIA", name: "甲册")
  catalog.add_volume(yi, id: "YI", name: "乙册")
end

raise "expected 10000 occurrences" unless catalog.all_fields.size == 10_000
puts "  resident content copies (shared content deduped): #{catalog.store.size}"
raise "dedup broken" unless catalog.store.size == 9999

map = jia.fields
timed("warm by-tag indexes (100 tags)") do
  100.times { |i| catalog.fields_for_tag(format("5%02d", i)) }
end

puts "Rotating 4 previews..."
previews = 4.times.map { catalog.preview }
raise "preview count" unless catalog.active_previews.size == 4
raise "store should stay deduped across previews" unless catalog.store.size == 9999
shared_key = catalog.store.key_for(shared)
raise "shared refcount should be 5 (live + 4 previews)" unless catalog.store.refcount(shared_key) == 5
catalog.verify_store!

puts "Applying one tag correction to the shared original..."
reindex_before = map.reindex_count
timed("correct shared tag 650 -> 651") { catalog.correct_tag(shared, "651") }

timed("2,000 repeated queries on unaffected 5xx tags") do
  2000.times { |i| catalog.fields_for_tag(format("5%02d", i % 100)) }
end
raise "unaffected queries triggered a full reindex" unless map.reindex_count == reindex_before
raise "corrected tag lookup failed" unless catalog.fields_for_tag("651").size == 2

puts "Rotating previews (close two, open one) and checking liveness..."
previews[0].close
previews[1].close
rotated = catalog.preview
catalog.verify_store!
puts "  alive content entries: #{catalog.store.size}; store stats: #{catalog.store.stats.inspect}"

Dir.mktmpdir do |dir|
  json_path = File.join(dir, "big-catalog.json")
  timed("write 10k-field catalog JSON") { catalog.save_json(json_path) }
  reread = timed("re-read 10k-field catalog JSON") { MARC::Catalog.load_json(json_path) }
  raise "read-back field count" unless reread.all_fields.size == 10_000
  raise "read-back correction missing" unless reread.fields_for_tag("651").size == 2
  reread.verify_store!
  puts "  read-back shared sources: " +
       reread.volume_by_id("JIA").fields("651").first.source.to_s + " | " +
       reread.volume_by_id("YI").fields("651").first.source.to_s
end

previews[2].close
previews[3].close
rotated.close
catalog.verify_store!
puts
puts "SCALE CHECK OK: 10,000 rows, preview rotation, refcount GC and read-back all consistent."
