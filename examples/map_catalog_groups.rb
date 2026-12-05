# Ground-service map catalog: several work groups reference position fixes
# from one point catalog. A fix referenced by several groups is counted once
# when the groups are merged; two distinct fixes that happen to share
# coordinates still count twice. No real geocoding service is used; centers
# follow the spherical 3-D convention of
# Geocoder::Calculations.geographic_center with an explicit no-direction
# threshold.
#
# Run with: ruby -Ilib examples/map_catalog_groups.rb

require "geocoder/map_catalog"

threshold = 1e-12

# Confirmed equator fixes. B at lon 180 and D at lon -180 are the same
# physical coordinates but distinct sampling events with distinct ids.
fixes = [
  { serial: 1, latitude: 0, longitude: 0,   sample_id: "sample-A" },
  { serial: 2, latitude: 0, longitude: 180, sample_id: "sample-B" },
  { serial: 3, latitude: 0, longitude: 90,  sample_id: "sample-C" },
  { serial: 4, latitude: 0, longitude: -180, sample_id: "sample-D" }
]

# References are serial ranges in the single point catalog. Group 甲 takes
# A and B; group 乙 takes B and C.
catalog = Geocoder::MapCatalog::Catalog.new(
  fixes: fixes,
  groups: {
    "甲" => [1..1, 2..2],
    "乙" => [2..2, 3..3]
  },
  threshold: threshold
)

first = catalog.query("甲")
puts "group 甲 alone: undirected=#{first.undirected?} " \
     "points=#{first.point_count} magnitude=#{first.vector_magnitude}"

merged = catalog.query(%w[甲 乙])
puts "groups 甲+乙: undirected=#{merged.undirected?} " \
     "center=#{merged.coordinates.inspect} points=#{merged.point_count}"
puts "members only expanded for the small list: " \
     "#{catalog.members(%w[甲 乙]).map(&:serial).inspect}"

# Withdraw 乙's last reference to C; the merged window loses its direction,
# but B still shows evidence from both groups while being counted once.
catalog.correct!(remove: { "乙" => [3..3] }, groups: %w[甲 乙])
after_removal = catalog.query(%w[甲 乙])
puts "after dropping C: undirected=#{after_removal.undirected?} " \
     "points=#{after_removal.point_count}"
puts "B evidence groups: #{catalog.groups_referencing(2).inspect} " \
     "(counted once in #{catalog.evidence(%w[甲 乙]).size} samples)"

# Add D, a distinct fix on B's coordinates, to group 甲. The window becomes
# locatable again even though B and D share coordinates.
restored = catalog.correct!(add: { "甲" => [4..4] }, groups: "甲")
puts "after adding coincident D: undirected=#{restored.undirected?} " \
     "center=#{restored.coordinates.inspect} points=#{restored.point_count}"

# Every previously issued center is retained for auditing.
puts "issued centers on record: #{catalog.issues.size} " \
     "(latest catalog version #{catalog.version})"
