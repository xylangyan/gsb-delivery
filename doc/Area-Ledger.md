# Area Ledger

`RGeo::Cartesian::AreaLedger` compares two revisions of one or more polygon
layers and produces an auditable old-face to new-face area change table. It is
designed for cases where the same physical boundary is delivered into more than
one layer and where refinements arrive in pieces.

## Why a ledger instead of a plain overlay

A geometric overlay computes one answer for the whole plane. That answer is
wrong for map revision accounting in three common situations:

1. **Layers are separate products.** A coastline update must not reassign a
   survey parcel just because the two share coordinates. The ledger never
   merges layers: each layer gets its own planar arrangement.
2. **A ring's orientation can carry meaning.** In a coastline layer a
   counterclockwise ring is land and a clockwise ring is water. A lake inside an
   island and an island inside a lake then classify independently. Polygon
   layers ignore orientation entirely.
3. **A refinement can arrive incomplete.** When a first delivery contains only
   the endpoints of a refined coastline, the ledger must not close it by
   assumption. Faces whose status genuinely depends on the missing edge become
   `:unknown`; already-agreed area stays confirmable.

## Basic usage

```ruby
ledger = RGeo::Cartesian::AreaLedger.new

ledger.add("parcels", "2019", old_parcels, regions: { "A" => parcel_a, "B" => parcel_b })
ledger.add("parcels", "2024", new_parcels, regions: { "A" => new_a,       "B" => new_b })
ledger.add("coast",   "2019", old_coast, kind: :coastline)
ledger.add("coast",   "2024", new_coast, kind: :coastline)

report = ledger.compare(old: "2019", new: "2024")

report.layer("parcels")[:classes]
# => { retained: ..., gained: ..., lost: ..., unchanged_water: ...,
#      old_land_pending: ..., old_water_pending: ..., unknown: ... }

report.layer("parcels")[:regions]          # per-parcel totals
report.layer("parcels")[:partitions]       # per-tile totals
report.layer("parcels")[:old_faces]        # old face -> new face changes
report.layer("parcels")[:edge_contributions] # one row per atomic edge
report.shared_edges                         # same physical edge across layers
report.balanced?                            # three-way reconciliation
```

## Options on `add`

| Option | Meaning |
| --- | --- |
| `closed:` | `nil` infers from geometry type, `true` treats a closed LineString as a polygon, `false` always treats the geometry as open linework. |
| `regions:` | Hash of stable parcel id to polygon geometry. Totals are reported per id. |
| `partitions:` | Hash of stable tile/sheet id to polygon geometry. Totals are reported per tile. |
| `role:` | `:land` (default) or `:water` for explicit water polygons. |
| `base:` | Stores the geometry as the agreed baseline of the revision, present in every batch prefix. |
| `delivery_id:` | A stable id used in batch transition reports. |
| `kind:` | Applied on the ledger layer when first created. `:polygon` or `:coastline`. |

## Change classes

| Class | Meaning |
| --- | --- |
| `:retained` | Land in both revisions. |
| `:gained` | Water in old, land in new. |
| `:lost` | Land in old, water in new. |
| `:unchanged_water` | Water in both revisions. |
| `:old_land_pending` | Land in old, but the new revision's open linework makes this face dependent on an unresolved edge. |
| `:old_water_pending` | Water in old, pending in new. |
| `:unknown` | Any other unresolved combination. |

Each per-region row additionally exposes `old_area`, `new_area`,
`area_delta`, `ring_direction` (`"ccw"`, `"cw"`, or `"mixed"`), `moved_to`,
and `reconciled`. `area_delta` is computed from the region's own geometry, not
from the neighbouring region's change, so two adjacent regions that share a
physical edge never double-count it.

Only `:gained` and `:lost` change the accountable land area. `:old_land_pending`
and `:old_water_pending` are reported under `report.layer(...)[:unknown]` and
never silently move into gain or loss.

## Edge contributions

Every atomic edge reports:

* `presence`: `shared`, `old_only`, `new_only`, `open_only`, or `partition_only`
* `contribution`: `retained`, `gain`, `loss`, `water`, `shared_region_boundary`,
  `shared_partition_boundary`, `region_boundary`, `partition_boundary`,
  `pending_open_linework`, `pending_unknown`, `unbounded`, or `mixed_change`
* `left` / `right`: the old/new status, region, partition, and face on each side
* `allocated_area_delta`: this edge's share of the layer's net land change
* `allocated_unknown_area`: this edge's share of unknown area

`allocated_area_delta` sums to `new_area - old_area` for the layer. The
reconciliation block verifies that identity together with the old and new
polygon areas.

## Batches

```ruby
report = ledger.compare_batches(old: "2019", new: "2024")
report.batches.each do |prefix|
  prefix.layer("coast")[:classes]
end

report.batch_transitions
# => [{layer_id:, from_batch:, to_batch:, previous_status: :unknown,
#      status: :water, area:, faces:, resolved_by_deliveries:,
#      newly_arrived_edges:}]
```

A batch prefix keeps the agreed old surface while no closed replacement has
arrived. The open chain is paired with the old boundary to form a *pending
patch*; only faces inside that patch are unknown. When the closed edge arrives,
`batch_transitions` reports exactly which faces became known and which
newly-arrived edges did it.

Once a closed delivery arrives, it supersedes earlier open deliveries. Open
deliveries that arrive after the last closed delivery are still unresolved.

## Reconciliation guarantees

For each layer the report exposes:

```ruby
result[:reconciliation]
# {
#   old_polygon_area:, computed_old_area:, old_delta:,
#   new_polygon_area:, computed_new_area:, new_delta:,
#   allocated_delta:, expected_delta:, delta_difference:,
#   balanced:
# }
```

`new_area` is computed from the new revision's own closed polygons and
classified by that revision, so "single-layer recomputation" and the change
table always agree. Because each layer is arranged independently, a shared edge
can be `gain` in the coastline layer and `retained` in the parcel layer; those
two answers are both correct and are reported separately.

## Reporting formats

`report.to_h` returns a complete hash. `report.to_json` serializes it. For a
spreadsheet-ready triple of tables (per region, per layer, per edge) there is

```ruby
File.write("area-changes.csv", report.to_csv)
```

The CSV has `table, layer, region, class, area` rows followed by
`table, layer, edge, left, right, contribution` rows.

Every edge row also carries `arrivals`: the revision and delivery sequence
that actually contain the edge. In a batch view this excludes edges that have
not arrived yet, even though the batch arrangement is built from the full
revision.
