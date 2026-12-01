# encoding: utf-8
require 'test_helper'

class ZoneAttributionTest < GeocoderTestCase

  def setup
    super
    @taveuni = Geocoder::ZoneAttribution::Zone.new(
      "Taveuni", [-17.2, 179.0, -16.4, -179.0])
    @westward = Geocoder::ZoneAttribution::Zone.new(
      "Westward", [-17.2, 179.0, -16.4, -179.6])
    @eastward = Geocoder::ZoneAttribution::Zone.new(
      "Eastward", [-17.2, -179.6, -16.4, -178.0])
    @coastal_zones = [@westward, @eastward]
  end

  # --- Zone ---------------------------------------------------------

  def test_zone_crossing_antimeridian_contains_points_on_both_sides
    assert @taveuni.crosses_antimeridian?
    assert @taveuni.contains_point?(-16.8, 179.8)
    assert @taveuni.contains_point?(-16.8, -179.8)
    assert !@taveuni.contains_point?(-16.8, 178.0)
    assert !@taveuni.contains_point?(-16.8, -178.0)
    assert !@taveuni.contains_point?(-18.0, 179.8)
  end

  def test_zone_not_crossing_antimeridian
    assert !@eastward.crosses_antimeridian?
    assert @eastward.contains_point?(-16.8, -179.4)
    assert !@eastward.contains_point?(-16.8, 179.8)
  end

  def test_zone_contains_box_crossing_antimeridian
    zone = Geocoder::ZoneAttribution::Zone.new(
      "Strait", [-17.2, 179.0, -16.4, -179.0])
    assert zone.contains_box?([-17.0, 179.5, -16.6, -179.5])
    assert !zone.contains_box?([-17.0, 179.5, -16.6, -178.9])
    assert !zone.contains_box?([-17.0, 178.5, -16.6, 179.5])
  end

  def test_zone_intersects_box_across_antimeridian
    assert @westward.intersects_box?([-17.0, 179.5, -16.6, -179.5])
    assert @eastward.intersects_box?([-17.0, 179.5, -16.6, -179.5])
    assert !@eastward.intersects_box?([-17.0, 179.0, -16.6, 180.0])
  end

  # --- Evidence -----------------------------------------------------

  def test_evidence_reports_rooftop_coordinates_as_provable
    result = Geocoder.search("Taveuni Meridian Road", lookup: :google).first
    evidence = Geocoder::ZoneAttribution::Evidence.new(result)
    assert_equal :google, evidence.source
    assert_equal "ROOFTOP", evidence.precision
    assert_equal :rooftop, evidence.precision_level
    assert evidence.precise?
    assert_equal :coordinates, evidence.kind
    assert evidence.provable?
    assert_equal [-16.81, 179.83, -16.81, 179.83], evidence.provable_box
  end

  def test_evidence_reports_real_bounds_as_provable
    result = Geocoder.search("Taveuni Long Estate", lookup: :google).first
    evidence = Geocoder::ZoneAttribution::Evidence.new(result)
    assert_equal :bounds, evidence.kind
    assert_equal [-17.0, 179.5, -16.6, -179.5], evidence.provable_box
  end

  def test_evidence_treats_viewport_as_display_only
    result = Geocoder.search("Taveuni Back Road", lookup: :yandex).first
    evidence = Geocoder::ZoneAttribution::Evidence.new(result)
    assert_equal :yandex, evidence.source
    assert_equal :street, evidence.precision_level
    assert !evidence.precise?
    assert_equal :viewport, evidence.kind
    assert !evidence.provable?
    assert_nil evidence.provable_box
    assert_not_nil evidence.viewport
  end

  # --- Determination ------------------------------------------------

  def test_observations_on_both_sides_of_antimeridian_merge_into_one_zone
    determination = Geocoder::ZoneAttribution.determine(
      "Taveuni Meridian Road",
      geocode_with_both("Taveuni Meridian Road"),
      [@taveuni])
    assert determination.attributed?
    assert_equal "Taveuni", determination.zone_name
    assert_equal [:coordinates, :coordinates],
      determination.evidence.map(&:kind)
  end

  def test_viewport_only_street_result_leaves_provable_interval_to_other_service
    determination = Geocoder::ZoneAttribution.determine(
      "Taveuni Back Road",
      geocode_with_both("Taveuni Back Road"),
      [@taveuni])
    assert determination.attributed?
    assert_equal "Taveuni", determination.zone_name
    kinds = determination.evidence.map(&:kind)
    assert kinds.include?(:coordinates)
    assert kinds.include?(:viewport)
  end

  def test_record_without_provable_interval_is_pending_missing_boundary
    determination = Geocoder::ZoneAttribution.determine(
      "Taveuni Unpaved Track",
      geocode_with_both("Taveuni Unpaved Track"),
      [@taveuni])
    assert determination.pending?
    assert_equal :missing_boundary, determination.reason
    assert_nil determination.zone
  end

  def test_record_with_bounds_spanning_two_zones_is_pending
    determination = Geocoder::ZoneAttribution.determine(
      "Taveuni Long Estate",
      geocode_with_both("Taveuni Long Estate"),
      @coastal_zones)
    assert determination.pending?
    assert_equal :spanning_zones, determination.reason
    assert_nil determination.zone
  end

  def test_rooftop_results_in_different_zones_are_a_conflict
    determination = Geocoder::ZoneAttribution.determine(
      "Taveuni Landing",
      geocode_with_both("Taveuni Landing"),
      @coastal_zones)
    assert determination.conflict?
    assert_equal :zones_disagree, determination.reason
    assert_nil determination.zone
    assert determination.evidence.all?(&:precise?)
  end

  # --- Batch report ---------------------------------------------------

  def test_report_groups_determinations_and_traces_records
    records = {
      "Taveuni Meridian Road" => geocode_with_both("Taveuni Meridian Road"),
      "Taveuni Back Road" => geocode_with_both("Taveuni Back Road"),
      "Taveuni Unpaved Track" => geocode_with_both("Taveuni Unpaved Track"),
      "Taveuni Long Estate" => geocode_with_both("Taveuni Long Estate"),
      "Taveuni Landing" => geocode_with_both("Taveuni Landing")
    }
    report = Geocoder::ZoneAttribution.attribute(records, @coastal_zones)

    assert_equal ["Taveuni Back Road", "Taveuni Meridian Road"],
      report.attributed.map(&:record).sort
    assert_equal ["Taveuni Long Estate", "Taveuni Unpaved Track"],
      report.pending.map(&:record).sort
    assert_equal ["Taveuni Landing"],
      report.conflicts.map(&:record)
    assert_equal ["Taveuni Unpaved Track"],
      report.missing_boundary.map(&:record)

    determination = report.for_record("Taveuni Landing")
    assert determination.conflict?
    assert_equal "Taveuni Landing", determination.record
    assert_equal "Westward",
      report.for_record("Taveuni Meridian Road").zone_name
  end

  private

  def geocode_with_both(address)
    [
      Geocoder.search(address, lookup: :google).first,
      Geocoder.search(address, lookup: :yandex).first
    ]
  end
end
