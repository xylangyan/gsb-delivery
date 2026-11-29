# frozen_string_literal: true

# -----------------------------------------------------------------------------
#
# Tests for RGeo::Cartesian::AreaLedger
#
# -----------------------------------------------------------------------------

require_relative "test_helper"

class CartesianAreaLedgerTest < Minitest::Test # :nodoc:
  def setup
    @factory = RGeo::Cartesian.simple_factory
  end

  # --- helpers --------------------------------------------------------------

  def ring(*coordinates)
    @factory.linear_ring(coordinates.map { |x, y| @factory.point(x, y) })
  end

  def polygon(*coordinates)
    @factory.polygon(ring(*coordinates))
  end

  def polygon_with_holes(shell, *holes)
    @factory.polygon(ring(*shell), holes.map { |hole| ring(*hole) })
  end

  def line(*coordinates)
    @factory.line_string(coordinates.map { |x, y| @factory.point(x, y) })
  end

  def ledger(tolerance: 1e-9)
    RGeo::Cartesian::AreaLedger.new(tolerance: tolerance)
  end

  def assert_area(expected, actual, delta = 1e-6, message = nil)
    assert_in_delta(expected, actual, delta, message)
  end

  # --- polygon area ---------------------------------------------------------

  def test_polygon_area_ignores_ring_direction
    counter_clockwise = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    clockwise = polygon([0, 0], [0, 4], [4, 4], [4, 0])

    assert_area(16.0, counter_clockwise.area)
    assert_area(16.0, clockwise.area)
    assert_equal(counter_clockwise.area, counter_clockwise.unsafe_area)
  end

  def test_polygon_area_subtracts_holes
    shape = polygon_with_holes(
      [[0, 0], [4, 0], [4, 4], [0, 4]],
      [[1, 1], [1, 2], [2, 2], [2, 1]]
    )

    assert_area(15.0, shape.area)
  end

  def test_multi_polygon_area_sums_polygons
    first = polygon([0, 0], [2, 0], [2, 2], [0, 2])
    second = polygon([3, 3], [5, 3], [5, 5], [3, 5])
    multi = @factory.multi_polygon([first, second])

    assert_area(8.0, multi.area)
  end

  # --- basic old/new comparison --------------------------------------------

  def test_gain_is_reported_and_reconciled
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    new_geometry = @factory.multi_polygon(
      [
        polygon([0, 0], [4, 0], [4, 4], [0, 4]),
        polygon([4, 0], [6, 0], [6, 2], [4, 2])
      ]
    )

    comparison = ledger
    comparison.add("A", "old", old_geometry)
    comparison.add("A", "new", new_geometry)
    result = comparison.compare(old: "old", new: "new").layer("A")

    assert_area(16.0, result[:old_area])
    assert_area(20.0, result[:new_area])
    assert_area(16.0, result[:classes][:retained])
    assert_area(4.0, result[:classes][:gained])
    assert_area(0.0, result[:classes][:lost])
    assert(result[:reconciliation][:balanced])
    assert_area(0.0, result[:reconciliation][:delta_difference])
  end

  def test_loss_is_reported_and_reconciled
    old_geometry = polygon([0, 0], [6, 0], [6, 4], [0, 4])
    new_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("A", "old", old_geometry)
    comparison.add("A", "new", new_geometry)
    result = comparison.compare(old: "old", new: "new").layer("A")

    assert_area(24.0, result[:old_area])
    assert_area(16.0, result[:new_area])
    assert_area(16.0, result[:classes][:retained])
    assert_area(8.0, result[:classes][:lost])
    assert_area(0.0, result[:classes][:gained])
    assert(result[:reconciliation][:balanced])
  end

  def test_unchanged_geometry_preserves_every_face
    shape = polygon([0, 0], [4, 0], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("A", "old", shape)
    comparison.add("A", "old-copy", polygon([0, 0], [4, 0], [4, 4], [0, 4]))
    result = comparison.compare(old: "old", new: "old-copy").layer("A")

    assert_area(16.0, result[:classes][:retained])
    assert_area(0.0, result[:classes][:gained])
    assert_area(0.0, result[:classes][:lost])
    assert(result[:reconciliation][:balanced])
  end

  # --- per-region accounting ------------------------------------------------

  def test_per_region_totals_and_shared_edge_direction
    a = polygon([0, 0], [2, 0], [2, 2], [0, 2])                         # ccw
    b = polygon([2, 0], [2, 2], [4, 2], [4, 0])                         # cw, same physical edge reversed
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    new_geometry = polygon([0, 0], [6, 0], [6, 4], [0, 4])

    comparison = ledger
    comparison.add(
      "A", "old", old_geometry,
      regions: { "A" => old_geometry }
    )
    comparison.add(
      "A", "new", new_geometry,
      regions: { "A" => new_geometry }
    )
    report = comparison.compare(old: "old", new: "new")
    result = report.layer("A")

    region = result[:regions].find { |row| row[:region_id] == "A" }
    assert_area(16.0, region[:old_area])
    assert_area(24.0, region[:new_area])
    assert_area(8.0, region[:classes][:gained])
    assert_equal("ccw", region[:ring_direction])

    # A and B are supplied as a separate two-parcel check below; here the
    # coastline gain is bounded by the new eastern edge.
    gain_edges = result[:edge_contributions].select { |edge| edge[:contribution] == "gain" }
    assert(gain_edges.any? { |edge| edge[:edge] == [[4.0, 0.0], [6.0, 0.0]] })
  end

  def test_adjacent_regions_share_a_physical_edge_without_moving_area
    region_a = polygon([0, 0], [2, 0], [2, 2], [0, 2])       # ccw
    region_b = polygon([2, 0], [2, 2], [4, 2], [4, 0])       # cw, same physical edge reversed
    whole = @factory.multi_polygon([region_a, region_b])

    comparison = ledger
    comparison.add(
      "A", "old", whole,
      regions: { "A" => region_a, "B" => region_b }
    )
    comparison.add(
      "A", "new", whole,
      regions: { "A" => region_a, "B" => region_b }
    )
    result = comparison.compare(old: "old", new: "new").layer("A")

    assert_area(8.0, result[:old_area])
    assert_area(8.0, result[:new_area])
    assert_area(8.0, result[:classes][:retained])
    assert_area(0.0, result[:classes][:gained])
    assert_area(0.0, result[:classes][:lost])

    shared = result[:edge_contributions].find do |edge|
      edge[:edge] == [[2.0, 0.0], [2.0, 2.0]]
    end
    refute_nil(shared)
    assert_equal("shared", shared[:presence])
    assert_includes(%w[retained shared_region_boundary], shared[:contribution])
    assert_area(0.0, shared[:allocated_area_delta])
  end

  # --- layer isolation ------------------------------------------------------

  def test_layers_are_never_merged_by_coordinate
    survey_edge = polygon([0, 0], [2, 0], [2, 2], [0, 2])
    parcel = polygon([0, 0], [2, 0], [2, 2], [0, 2])

    # The coastline layer has an extra vertex on the shared edge. If the two
    # layers were merged by coordinate, the parcel would be cut in two.
    old_coast = @factory.multi_polygon(
      [
        polygon([0, 0], [2, 0], [2, 2], [0, 2])
      ]
    )
    new_coast = @factory.multi_polygon(
      [
        polygon([0, 0], [2, 0], [2, 2], [0, 2]),
        polygon([2, 0], [4, 0], [4, 2], [2, 2])
      ]
    )

    comparison = ledger
    comparison.add("survey", "old", survey_edge, regions: { "P" => parcel })
    comparison.add("survey", "new", survey_edge, regions: { "P" => parcel })
    comparison.add("coast", "old", old_coast)
    comparison.add("coast", "new", new_coast)
    report = comparison.compare(old: "old", new: "new")

    survey = report.layer("survey")
    assert_area(4.0, survey[:classes][:retained])
    assert_area(0.0, survey[:classes][:gained])
    assert_equal(1, survey[:old_faces].size)
    assert_equal(1, survey[:new_faces].size)
    assert_equal("P", survey[:old_faces].first[:region_id])

    coast = report.layer("coast")
    assert_area(4.0, coast[:classes][:gained])
    assert(coast[:reconciliation][:balanced])
  end

  # --- coastline winding ----------------------------------------------------

  def test_coastline_island_inside_lake_becomes_land
    outer = ring([0, 0], [10, 0], [10, 10], [0, 10])
    lake = ring([4, 4], [4, 6], [6, 6], [6, 4])                     # cw = water
    island = ring([4.5, 4.5], [5.5, 4.5], [5.5, 5.5], [4.5, 5.5])   # ccw = land

    old_geometry = @factory.polygon(outer, [lake])
    new_geometry = @factory.polygon(outer, [lake, island])

    comparison = ledger
    comparison.add("coast", "old", old_geometry, kind: :coastline)
    comparison.add("coast", "new", new_geometry, kind: :coastline)
    result = comparison.compare(old: "old", new: "new").layer("coast")

    assert_area(96.0, result[:old_area])
    assert_area(97.0, result[:new_area])
    assert_area(1.0, result[:classes][:gained])
    assert_area(3.0, result[:classes][:unchanged_water])
    assert(result[:reconciliation][:balanced])
  end

  def test_polygon_layer_ignores_ring_orientation
    outer = ring([0, 0], [10, 0], [10, 10], [0, 10])
    clockwise_hole = ring([4, 4], [4, 6], [6, 6], [6, 4])
    shape = @factory.polygon(outer, [clockwise_hole])

    comparison = ledger
    comparison.add("parcels", "old", shape)
    comparison.add("parcels", "new", shape)
    result = comparison.compare(old: "old", new: "new").layer("parcels")

    assert_area(96.0, result[:old_area])
    assert_area(96.0, result[:classes][:retained])
    assert(result[:reconciliation][:balanced])
  end

  # --- partitions -----------------------------------------------------------

  def test_partitions_reconcile_to_layer_total
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    new_geometry = @factory.multi_polygon(
      [
        polygon([0, 0], [4, 0], [4, 4], [0, 4]),
        polygon([4, 0], [6, 0], [6, 2], [4, 2])
      ]
    )

    comparison = ledger
    comparison.add(
      "coast", "old", old_geometry,
      partitions: {
        "sheet-1" => polygon([0, 0], [2, 0], [2, 4], [0, 4]),
        "sheet-2" => polygon([2, 0], [6, 0], [6, 4], [2, 4])
      }
    )
    comparison.add(
      "coast", "new", new_geometry,
      partitions: {
        "sheet-1" => polygon([0, 0], [2, 0], [2, 4], [0, 4]),
        "sheet-2" => polygon([2, 0], [6, 0], [6, 4], [2, 4])
      }
    )
    result = comparison.compare(old: "old", new: "new").layer("coast")

    partitions = result[:partitions].to_h { |row| [row[:partition_id], row] }
    assert_area(8.0, partitions["sheet-1"][:old_area])
    assert_area(8.0, partitions["sheet-1"][:new_area])
    assert_area(8.0, partitions["sheet-2"][:old_area])
    assert_area(12.0, partitions["sheet-2"][:new_area])
    assert_area(
      result[:new_area],
      partitions.values.sum { |row| row[:new_area] }
    )
  end

  # --- batches: endpoint-only first, closed edge second --------------------

  def test_first_batch_keeps_confirmed_land_and_flags_only_patch
    old_geometry = polygon([0, 0], [4, 0], [4.5, 0.5], [4, 1], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("coast", "old", old_geometry)
    comparison.add(
      "coast", "new", line([4, 0], [4, 1]),
      closed: false, delivery_id: "endpoints"
    )
    comparison.add(
      "coast", "new",
      polygon([0, 0], [4, 0], [4.2, 0.5], [4, 1], [4, 4], [0, 4]),
      closed: true, delivery_id: "closed-refined"
    )

    report = comparison.compare_batches(old: "old", new: "new")
    first = report.batches.first.layer("coast")

    assert_area(16.25, first[:old_area])
    assert_area(16.25, first[:new_area])
    assert_area(16.1, first[:classes][:retained])
    assert_area(0.15, first[:classes][:old_land_pending])
    assert_area(0.15, first[:unknown][:area])
    assert_equal([[[4.0, 0.0], [4.0, 1.0]]], first[:unknown][:open_segments])
    assert(first[:reconciliation][:balanced])
  end

  def test_second_batch_resolves_the_patch_and_records_the_edge
    old_geometry = polygon([0, 0], [4, 0], [4.5, 0.5], [4, 1], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("coast", "old", old_geometry)
    comparison.add(
      "coast", "new", line([4, 0], [4, 1]),
      closed: false, delivery_id: "endpoints"
    )
    comparison.add(
      "coast", "new",
      polygon([0, 0], [4, 0], [4.2, 0.5], [4, 1], [4, 4], [0, 4]),
      closed: true, delivery_id: "closed-refined"
    )

    report = comparison.compare_batches(old: "old", new: "new")
    second = report.batches.last.layer("coast")

    assert_area(16.25, second[:old_area])
    assert_area(16.1, second[:new_area])
    assert_area(16.1, second[:classes][:retained])
    assert_area(0.15, second[:classes][:lost])
    assert_area(0.0, second[:unknown][:area])
    assert(second[:reconciliation][:balanced])

    transition = report.batch_transitions.first
    refute_nil(transition)
    assert_equal("coast", transition[:layer_id])
    assert_equal(:water, transition[:status])
    assert_area(0.15, transition[:area])
    assert_includes(transition[:resolved_by_deliveries], "closed-refined")
    assert_includes(
      transition[:newly_arrived_edges],
      [[4.0, 0.0], [4.2, 0.5]]
    )
  end

  def test_open_line_never_completes_a_polygon_by_assumption
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("coast", "old", old_geometry)
    # An L-shaped pair of open segments whose endpoints both touch the old
    # boundary. Closing it would invent a triangle; the ledger must not.
    comparison.add(
      "coast", "new", line([4, 1], [3, 1], [3, 2]),
      closed: false, delivery_id: "open-fragment"
    )
    result = comparison.compare(old: "old", new: "new").layer("coast")

    assert_area(16.0, result[:old_area])
    assert_area(16.0, result[:new_area])
    assert_area(0.0, result[:classes][:gained])
    assert_area(0.0, result[:classes][:lost])
    assert(result[:unknown][:area] >= 0.0)
    assert(result[:reconciliation][:balanced])
  end

  # --- cross-layer shared edges --------------------------------------------

  def test_shared_edges_report_each_layer_independently
    coast_old = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    coast_new = @factory.multi_polygon(
      [
        polygon([0, 0], [4, 0], [4, 4], [0, 4]),
        polygon([4, 0], [6, 0], [6, 2], [4, 2])
      ]
    )
    survey = polygon([0, 0], [4, 0], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("coast", "old", coast_old)
    comparison.add("coast", "new", coast_new)
    comparison.add("survey", "old", survey, regions: { "A" => survey })
    comparison.add("survey", "new", survey, regions: { "A" => survey })
    report = comparison.compare(old: "old", new: "new")

    coast_edge = report.edge_contributions("coast").find do |edge|
      edge[:edge] == [[4.0, 0.0], [4.0, 2.0]]
    end
    refute_nil(coast_edge)
    assert_equal("gain", coast_edge[:contribution])

    # The survey layer did not re-split its edge, so it still reports the
    # whole physical edge. The shared-edge table is what reconciles the two
    # vertex sets.
    survey_whole = report.edge_contributions("survey").find do |edge|
      edge[:edge] == [[4.0, 0.0], [4.0, 4.0]]
    end
    refute_nil(survey_whole)
    assert_equal("retained", survey_whole[:contribution])
    assert_equal("shared", survey_whole[:presence])

    shared = report.shared_edges.find do |row|
      row[:edge] == [[4.0, 0.0], [4.0, 2.0]]
    end
    refute_nil(shared)
    assert_equal(%w[coast survey], shared[:layers].map { |layer| layer[:layer_id] }.sort)
    coast_share = shared[:layers].find { |layer| layer[:layer_id] == "coast" }
    survey_share = shared[:layers].find { |layer| layer[:layer_id] == "survey" }
    assert_equal("gain", coast_share[:contribution])
    assert_operator(coast_share[:allocated_area_delta], :>, 0.0)
    assert_equal("retained", survey_share[:contribution])
    assert_area(0.0, survey_share[:allocated_area_delta])
  end

  # --- reporting ------------------------------------------------------------

  def test_to_h_and_json_are_stable_and_complete
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    new_geometry = @factory.multi_polygon(
      [
        polygon([0, 0], [4, 0], [4, 4], [0, 4]),
        polygon([4, 0], [6, 0], [6, 2], [4, 2])
      ]
    )

    comparison = ledger
    comparison.add("coast", "old", old_geometry)
    comparison.add("coast", "new", new_geometry)
    report = comparison.compare(old: "old", new: "new")

    hash = report.to_h
    assert_equal("old", hash[:old])
    assert_equal("new", hash[:new])
    assert(hash[:summary][:balanced])
    assert_equal(1, hash[:layers].size)
    refute_empty(hash[:layers].first[:edge_contributions])

    parsed = JSON.parse(report.to_json)
    assert_equal("coast", parsed["layers"].first["layer_id"])
    assert_in_delta(4.0, parsed["layers"].first["classes"]["gained"], 1e-6)

    csv = report.to_csv
    assert_includes(csv, "table,layer,region,class,area")
    assert_includes(csv, "region,coast,(whole),gained,4.000000")
    assert_includes(csv, "table,layer,edge,left,right,contribution")
  end

  def test_batch_report_serializes_to_json
    old_geometry = polygon([0, 0], [4, 0], [4.5, 0.5], [4, 1], [4, 4], [0, 4])

    comparison = ledger
    comparison.add("coast", "old", old_geometry)
    comparison.add(
      "coast", "new", line([4, 0], [4, 1]),
      closed: false, delivery_id: "endpoints"
    )
    comparison.add(
      "coast", "new",
      polygon([0, 0], [4, 0], [4.2, 0.5], [4, 1], [4, 4], [0, 4]),
      closed: true, delivery_id: "closed"
    )
    report = comparison.compare_batches(old: "old", new: "new")
    parsed = JSON.parse(report.to_json)

    assert_equal(2, parsed["batches"].size)
    assert_equal(1, parsed["batch_transitions"].size)
    assert(parsed["summary"]["balanced"])
  end

  def test_flat_csv_lists_every_edge_with_its_contribution
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    new_geometry = polygon([0, 0], [6, 0], [6, 4], [0, 4])

    comparison = ledger
    comparison.add("A", "old", old_geometry)
    comparison.add("A", "new", new_geometry)
    csv = comparison.compare(old: "old", new: "new").to_csv

    assert_includes(csv, "edge,A")
    assert_includes(csv, "gain")
  end

  # --- prompt-shaped regression: two regions + coastline batches -----------

  def test_two_regions_and_coastline_batches_match_each_region
    region_a = polygon([0, 0], [0, 4], [4, 4], [4, 0])       # clockwise
    region_b = polygon([4, 0], [4, 4], [8, 4], [8, 0])       # shared x=4, reversed
    coast_old = polygon([0, 0], [8, 0], [8, 4], [0, 4])
    detour = line([3, 4], [3, 3.5], [5, 3.5], [5, 4])
    coast_new = polygon(
      [0, 0], [8, 0], [8, 4], [5, 4], [5, 3.5], [3, 3.5], [3, 4], [0, 4]
    )

    comparison = ledger
    comparison.add("A", "old", region_a, regions: { "A" => region_a })
    comparison.add("A", "new", region_a, regions: { "A" => region_a })
    comparison.add("B", "old", region_b, regions: { "B" => region_b })
    comparison.add("B", "new", region_b, regions: { "B" => region_b })
    comparison.add("coast", "old", coast_old, kind: :coastline)
    comparison.add("coast", "new", detour, closed: false, delivery_id: "detour-endpoints")
    comparison.add("coast", "new", coast_new, closed: true, delivery_id: "detour-closed")

    report = comparison.compare_batches(old: "old", new: "new")

    region_a_result = report.layer("A")
    region_b_result = report.layer("B")
    coast_result = report.layer("coast")

    assert_area(16.0, region_a_result[:old_area])
    assert_area(16.0, region_a_result[:new_area])
    assert_area(16.0, region_b_result[:old_area])
    assert_area(16.0, region_b_result[:new_area])
    assert_area(32.0, coast_result[:old_area])
    assert_area(31.0, coast_result[:new_area])
    assert_area(1.0, coast_result[:classes][:lost])
    assert_equal("cw", region_a_result[:regions].first[:ring_direction])

    # The shared x=4 edge is physically one edge but is retained in A and B.
    shared = report.shared_edges.find do |edge|
      edge[:edge] == [[4.0, 0.0], [4.0, 4.0]]
    end
    refute_nil(shared)
    assert_equal(%w[A B], shared[:layers].map { |layer| layer[:layer_id] }.sort)
    shared[:layers].each do |layer|
      assert_equal("retained", layer[:contribution])
      assert_area(0.0, layer[:allocated_area_delta])
    end

    # The coastline never touches A or B's ledger totals.
    assert(report.balanced?)

    # First batch: whole shore remains confirmed, only the 1.0 detour is pending.
    first = report.batches.first.layer("coast")
    assert_area(31.0, first[:classes][:retained])
    assert_area(1.0, first[:classes][:old_land_pending])
    assert_area(1.0, first[:unknown][:area])

    # Second batch: the 1.0 patch becomes water, and the transition names the
    # delivery and the edges that made it accountable.
    transition = report.batch_transitions.find { |row| row[:status] == :water }
    refute_nil(transition)
    assert_area(1.0, transition[:area])
    assert_includes(transition[:resolved_by_deliveries], "detour-closed")
    assert_includes(transition[:newly_arrived_edges], [[3.0, 3.5], [5.0, 3.5]])
  end

  def test_region_total_includes_area_that_joined_the_region
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    new_geometry = polygon([0, 0], [6, 0], [6, 4], [0, 4])

    comparison = ledger
    comparison.add(
      "A", "old", old_geometry,
      regions: { "A" => old_geometry }
    )
    comparison.add(
      "A", "new", new_geometry,
      regions: { "A" => new_geometry }
    )
    region = comparison.compare(old: "old", new: "new").layer("A")[:regions].first

    assert_area(16.0, region[:old_area])
    assert_area(24.0, region[:new_area])
    assert_area(8.0, region[:area_delta])
    assert_area(8.0, region[:classes][:gained])
    assert(region[:reconciled])
  end

  def test_unknown_revision_raises_instead_of_comparing_a_layer_to_itself
    comparison = ledger
    comparison.add("A", "old", polygon([0, 0], [2, 0], [2, 2], [0, 2]))

    error = assert_raises(ArgumentError) do
      comparison.compare(old: "typographical-error", new: "old")
    end
    assert_includes(error.message, "Unknown revision")
  end

  def test_layer_missing_a_revision_is_unchanged
    comparison = ledger
    comparison.add("A", "old", polygon([0, 0], [2, 0], [2, 2], [0, 2]))
    comparison.add("B", "new", polygon([3, 0], [5, 0], [5, 2], [3, 2]))

    report = comparison.compare(old: "old", new: "new")
    result_a = report.layer("A")
    result_b = report.layer("B")

    assert_area(4.0, result_a[:old_area])
    assert_area(4.0, result_a[:new_area])
    assert_area(4.0, result_a[:classes][:retained])
    assert_area(4.0, result_b[:old_area])
    assert_area(4.0, result_b[:new_area])
  end

  def test_empty_polygon_is_a_real_loss_not_a_missing_arrival
    old_geometry = polygon([0, 0], [4, 0], [4, 4], [0, 4])
    empty = @factory.multi_polygon([])

    comparison = ledger
    comparison.add("A", "old", old_geometry)
    comparison.add("A", "new", empty)
    result = comparison.compare(old: "old", new: "new").layer("A")

    assert_area(16.0, result[:old_area])
    assert_area(0.0, result[:new_area])
    assert_area(16.0, result[:classes][:lost])
    assert(result[:reconciliation][:balanced])
  end
end
