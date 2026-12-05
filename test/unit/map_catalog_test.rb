# encoding: utf-8
require 'test_helper'
require 'geocoder/map_catalog'

class MapCatalogTest < GeocoderTestCase
  THRESHOLD = 1e-12

  # Equator samples: A at lon 0, B at lon 180, C at lon 90. D shares B's
  # coordinates but is a distinct sampling event. D is registered in the
  # point catalog up front and only referenced after a later correction.
  def equator_fixes
    [
      { serial: 1, latitude: 0, longitude: 0,   sample_id: "sample-A" },
      { serial: 2, latitude: 0, longitude: 180, sample_id: "sample-B" },
      { serial: 3, latitude: 0, longitude: 90,  sample_id: "sample-C" },
      { serial: 4, latitude: 0, longitude: -180, sample_id: "sample-D" }
    ]
  end

  # Group 甲 references A and B; group 乙 references B and C. References are
  # serial ranges of the single point catalog, one range per fix here so a
  # correction can withdraw a single last reference.
  def equator_groups
    {
      "甲" => [1..1, 2..2],
      "乙" => [2..2, 3..3]
    }
  end

  def build_catalog
    Geocoder::MapCatalog::Catalog.new(
      fixes: equator_fixes,
      groups: equator_groups,
      threshold: THRESHOLD
    )
  end

  # --- undirected vector and merged center ---

  def test_antipodal_pair_has_no_direction
    result = build_catalog.query("甲")
    assert result.undirected?
    assert_equal 2, result.point_count
    assert_equal [1, 2], result.fix_serials
    assert result.vector_magnitude <= THRESHOLD
  end

  def test_native_geographic_center_emits_default_but_catalog_does_not
    # The built-in method has no undirected guard: a floating-point residual
    # from sin(pi) makes it emit a spurious 90 degree center for an
    # antipodal pair whose summed vector has no real direction. The catalog
    # must not invent such a default center.
    native = Geocoder::Calculations.geographic_center([[0, 0], [0, 180]])
    assert_equal 90.0, native[1]
    assert build_catalog.query("甲").undirected?
  end

  def test_merged_window_counts_shared_fix_once_and_locates_90_east
    result = build_catalog.query(%w[甲 乙])
    assert !result.undirected?
    assert_equal 3, result.point_count
    assert_equal [1, 2, 3], result.fix_serials
    assert_in_delta 0.0, result.latitude, 1e-12
    assert_in_delta 90.0, result.longitude, 1e-12
  end

  def test_component_sums_match_manual_unit_vectors
    catalog = build_catalog
    sums = catalog.component_sums(%w[甲 乙])
    # A(1,0,0) + B(-1,0,0) + C(0,1,0), B deduplicated across groups.
    assert_in_delta 0.0, sums[0], 1e-12
    assert_in_delta 1.0, sums[1], 1e-12
    assert_in_delta 0.0, sums[2], 1e-12
  end

  # --- corrections and evidence ---

  def test_removing_last_reference_to_c_leaves_merged_window_undirected
    catalog = build_catalog
    issued = catalog.query(%w[甲 乙])
    assert !issued.undirected?

    corrected = catalog.correct!(remove: { "乙" => [3..3] }, groups: %w[甲 乙])
    assert corrected.undirected?
    assert_equal 2, corrected.point_count
    assert_equal [1, 2], corrected.fix_serials

    # B still carries evidence from both groups but is counted once.
    assert_equal %w[甲 乙], catalog.groups_referencing(2)
    evidence = catalog.evidence(%w[甲 乙])
    assert_equal %w[甲 乙], evidence.fetch("sample-B")
    assert !evidence.key?("sample-C")
    assert_equal 2, evidence.size
  end

  def test_only_fixes_with_live_group_references_are_used
    catalog = build_catalog
    catalog.correct!(remove: { "甲" => [1..1] }, groups: "甲")
    result = catalog.query("甲")
    assert_equal [2], result.fix_serials
  end

  def test_coincident_distinct_fixes_restore_a_direction
    catalog = build_catalog
    catalog.correct!(remove: { "乙" => [3..3] })
    assert catalog.query(%w[甲 乙]).undirected?

    # D sits exactly on B's coordinates but has its own sample id.
    result = catalog.correct!(add: { "甲" => [4..4] }, groups: "甲")
    assert !result.undirected?
    assert_equal 3, result.point_count
    assert_equal [1, 2, 4], result.fix_serials
    # A + B + D points at lon 180; the half-open display interval maps it
    # to -180 rather than emitting +180.
    assert_in_delta(-180.0, result.longitude, 1e-12)
    assert result.longitude >= -180.0 && result.longitude < 180.0
  end

  def test_coincident_coordinates_count_as_two_points
    catalog = build_catalog
    catalog.correct!(add: { "甲" => [4..4] })
    b_fix = catalog.members("甲").find { |fix| fix.serial == 2 }
    d_fix = catalog.members("甲").find { |fix| fix.serial == 4 }
    assert_equal b_fix.coordinates, d_fix.coordinates
    assert b_fix.sample_id != d_fix.sample_id
    assert_equal 3, catalog.query("甲").point_count
  end

  # --- half-open longitude interval ---

  def test_longitude_is_normalized_to_half_open_interval
    { 180 => -180.0, -180 => -180.0, 181 => -179.0, 270 => -90.0,
      -181 => 179.0, 90 => 90.0 }.each do |input, expected|
      fix = Geocoder::MapCatalog::Fix.new(1, 0, input, "s")
      assert_equal expected, fix.longitude
      assert fix.longitude >= -180.0 && fix.longitude < 180.0
    end
  end

  # --- overlapping reference ranges ---

  def test_heavily_overlapping_ranges_dedup_by_physical_sample
    catalog = Geocoder::MapCatalog::Catalog.new(
      fixes: equator_fixes,
      groups: {
        "甲" => [1..3, 2..2, 1..2],
        "乙" => [2..3, 3..3]
      },
      threshold: THRESHOLD
    )
    result = catalog.query(%w[甲 乙])
    assert_equal [1, 2, 3], result.fix_serials
    assert_equal 3, result.point_count

    # A new view registered as one broad overlapping range changes nothing.
    catalog.correct!(add: { "乙" => [1..3] })
    again = catalog.query(%w[甲 乙])
    assert_equal [1, 2, 3], again.fix_serials
    assert_equal 3, again.point_count
    assert_in_delta 90.0, again.longitude, 1e-12
  end

  def test_member_list_is_only_expanded_on_request
    catalog = build_catalog
    members = catalog.members(%w[甲 乙])
    assert_equal [1, 2, 3], members.map(&:serial)
    assert members.all? { |member| member.is_a?(Geocoder::MapCatalog::Fix) }
  end

  # --- versioning and re-auditing issued centers ---

  def test_issued_centers_remain_auditable_after_corrections
    catalog = build_catalog
    catalog.query(%w[甲 乙])
    issue = catalog.issues.last
    assert_equal 1, issue.version
    assert_equal [1, 2, 3], issue.fix_serials
    assert_in_delta 90.0, issue.longitude, 1e-12

    catalog.correct!(remove: { "乙" => [3..3] })
    assert_equal 2, catalog.version
    recheck = catalog.recheck(issue)
    assert !recheck.same_members
    assert !recheck.same_center
    assert recheck.current.undirected?

    # The previously issued center is still intact for the record.
    assert_in_delta 90.0, recheck.issue.longitude, 1e-12

    catalog.correct!(add: { "乙" => [3..3] })
    assert_equal 3, catalog.version
    restored = catalog.recheck(issue)
    assert restored.same_members
    assert restored.same_center
  end

  # --- cross-check against the native geographic_center ---

  def test_center_matches_native_geographic_center_for_ordinary_points
    ordinary = [
      { serial: 1, latitude: 40.72,  longitude: -74.0,   sample_id: "nyc" },
      { serial: 2, latitude: 34.05,  longitude: -118.25, sample_id: "la" },
      { serial: 3, latitude: 51.50,  longitude: -0.12,   sample_id: "london" },
      { serial: 4, latitude: 35.68,  longitude: 139.69,  sample_id: "tokyo" },
      { serial: 5, latitude: -33.86, longitude: 151.20,  sample_id: "sydney" }
    ]
    catalog = Geocoder::MapCatalog::Catalog.new(
      fixes: ordinary,
      groups: { "one" => [1..3], "two" => [2..5] },
      threshold: THRESHOLD
    )
    result = catalog.query(%w[one two])
    native = Geocoder::Calculations.geographic_center(
      ordinary.map { |attributes| [attributes[:latitude], attributes[:longitude]] }
    )
    assert_equal 5, result.point_count
    assert_in_delta native[0], result.latitude, 1e-12
    assert_in_delta native[1], result.longitude, 1e-12
  end

  def test_merged_center_never_feeds_normalized_group_centers_back
    ordinary = [
      { serial: 1, latitude: 40.72, longitude: -74.0,   sample_id: "nyc" },
      { serial: 2, latitude: 34.05, longitude: -118.25, sample_id: "la" },
      { serial: 3, latitude: 51.50, longitude: -0.12,   sample_id: "london" }
    ]
    catalog = Geocoder::MapCatalog::Catalog.new(
      fixes: ordinary,
      groups: { "one" => [1..2], "two" => [2..3] },
      threshold: THRESHOLD
    )
    result = catalog.query(%w[one two])
    native = Geocoder::Calculations.geographic_center(
      ordinary.map { |attributes| [attributes[:latitude], attributes[:longitude]] }
    )
    assert_in_delta native[0], result.latitude, 1e-12
    assert_in_delta native[1], result.longitude, 1e-12
  end

  # --- validation ---

  def test_rejects_unknown_groups_ranges_and_bad_inputs
    assert_raises(Geocoder::MapCatalog::CatalogError) do
      build_catalog.query("missing")
    end
    assert_raises(Geocoder::MapCatalog::CatalogError) do
      Geocoder::MapCatalog::Catalog.new(
        fixes: equator_fixes, groups: { "甲" => [9..9] }, threshold: THRESHOLD
      )
    end
    assert_raises(Geocoder::MapCatalog::CatalogError) do
      Geocoder::MapCatalog::Catalog.new(
        fixes: equator_fixes, groups: equator_groups, threshold: -1
      )
    end
    assert_raises(Geocoder::MapCatalog::CatalogError) do
      Geocoder::MapCatalog::Fix.new(0, 0, 0, "s")
    end
    assert_raises(Geocoder::MapCatalog::CatalogError) do
      Geocoder::MapCatalog::Fix.new(1, 91, 0, "s")
    end
  end

  def test_threshold_can_be_overridden_per_query
    catalog = build_catalog
    assert catalog.query("甲", threshold: 1e-12).undirected?

    # With a strict zero threshold the ~1e-16 floating-point residual of the
    # antipodal sum survives, which is exactly why a real threshold is used.
    residual = catalog.query("甲", threshold: 0.0)
    assert !residual.undirected?
    assert residual.vector_magnitude > 0.0
    assert residual.vector_magnitude < 1e-12

    directed = catalog.query(%w[甲 乙], threshold: 1e-12)
    assert !directed.undirected?
    assert directed.vector_magnitude > 1e-12
  end
end
