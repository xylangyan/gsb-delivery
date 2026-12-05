# frozen_string_literal: true

require "minitest/autorun"
require_relative "../lib/rgeo-geojson"

class ArchiveTest < Minitest::Test # :nodoc:
  PACKAGE_ROOT = File.expand_path("fixtures/survey_package", __dir__)

  def setup
    @geo_factory = RGeo::Cartesian.simple_factory(srid: 4326)
  end

  def load_package(name)
    RGeo::GeoJSON::Archive.load_package(File.join(PACKAGE_ROOT, name), geo_factory: @geo_factory)
  end

  def point_geometry(text)
    geometry = RGeo::GeoJSON.decode(text, geo_factory: @geo_factory)
    geometry
  end

  def test_package_reopens_with_rgeo
    archive = load_package("consistent")

    assert_equal 4, archive.occurrences.size
    assert_equal "GEOMETRYCOLLECTION EMPTY", archive.occurrences[1].geometry.as_text
    assert_equal "POINT (0.0 0.0)", archive.supplement("P").geometry.as_text
    assert_equal "POINT (1.0 0.0)", archive.supplement("Q").geometry.as_text
    assert_equal "56e2dd6bdd2ce5146e733d1735a84c6f2374df2c", archive.provenance["snapshot_commit"]
    assert_equal "https://github.com/rgeo/rgeo-geojson", archive.provenance["upstream"]
  end

  def test_two_source_versions_use_the_same_attribution
    archive = load_package("consistent")

    morning = archive.report_at(Time.new(2026, 12, 5, 9, 0, 0, "+08:00"))
    evening = archive.report_at(Time.new(2026, 12, 5, 18, 0, 0, "+08:00"))

    assert_equal ["P", "Q"], morning.sheets.first.pins.keys.sort
    assert_equal morning.sheets.first.pins, evening.sheets.last.pins
    assert_equal [["P", 3], ["Q", 4]],
                 evening.sheets.last.pins.map { |label, key| [label, key[1]] }.sort
  end

  def test_geometry_is_determined_for_null_empty_and_attributed_occurrences
    report = load_package("consistent").report_at(nil)

    assert_equal [true, true, true, true], report.entries.map(&:geometry_determined?)
    assert_equal [nil, nil, "P", "Q"], report.entries.map(&:pinned_supplement)
    assert_equal %i[confirmed_null confirmed_empty determined determined],
                 report.entries.map(&:status)
  end

  def test_supplement_candidates_exclude_wrong_crew
    archive = load_package("consistent")
    occurrence_a = archive.occurrences[2]
    occurrence_b = archive.occurrences[3]

    assert archive.supplement("P").candidate_for?(occurrence_a)
    assert archive.supplement("P").candidate_for?(occurrence_b)
    assert archive.supplement("Q").candidate_for?(occurrence_b)
    refute archive.supplement("Q").candidate_for?(occurrence_a)
  end

  def test_morning_alone_is_not_yet_conflicting
    report = load_package("conflict").report_at(Time.new(2026, 12, 5, 9, 0, 0, "+08:00"))

    assert report.conflict_free?
    assert report.sheets.first.valid?
    assert_equal({ "P" => ["P-7", 4] }, report.sheets.first.pins)
    assert report.entries[2].unfilled?
    assert_equal "P", report.entries[3].pinned_supplement
  end

  def test_evening_makes_the_version_conflict_without_moving_p
    report = load_package("conflict").report_at(nil)

    assert report.conflicts?
    assert report.sheets.last.conflict?
    refute report.sheets.first.conflict?
    assert_equal({ "P" => ["P-7", 4] }, report.sheets.last.pins)
    assert_equal 1, report.conflicts.size
    assert_match(/keeping P=>/, report.conflicts.first[:message])
    assert_equal %w[P Q], report.conflicts.first[:eligible_supplements]
    assert_empty report.conflicts.first[:late_supplements]
  end

  def test_ambiguous_occurrence_has_two_joint_explanations
    archive = RGeo::GeoJSON::Archive.new(
      File.read(File.join(PACKAGE_ROOT, "consistent", "directory.geojson")),
      geo_factory: @geo_factory
    )
    %w[P Q].each do |label|
      archive.add_supplement(RGeo::GeoJSON::Supplement.from_geojson(
        label: label,
        id: "P-7",
        geometry: point_geometry(File.read(File.join(PACKAGE_ROOT, "consistent", "supplement_#{label.downcase}.geojson"))),
        candidates: label == "Q" ? [{ "crew" => "B" }] : [],
        geo_factory: @geo_factory
      ))
    end

    report = archive.report_at(nil)

    ambiguous = report.entries[2]
    assert ambiguous.ambiguous?
    assert_equal %w[P], ambiguous.possible_geometries.map { |entry| entry[:supplement] }
    assert ambiguous.unfilled_possible?
    assert_equal 2, ambiguous.interpretations.size

    second = report.entries[3]
    assert second.ambiguous?
    assert_equal %w[P Q], second.possible_geometries.map { |entry| entry[:supplement] }
    assert second.unfilled_possible?
    assert_equal 3, second.interpretations.size
  end

  def test_withdrawal_keeps_earlier_report_intact
    archive = load_package("withdrawn")

    before = archive.report_at(Time.new(2026, 12, 5, 9, 30, 0, "+08:00"))
    after = archive.report_at(Time.new(2026, 12, 5, 11, 30, 0, "+08:00"))

    assert before.conflict_free?
    assert_equal({ "P" => ["P-7", 3], "Q" => ["P-7", 4] }, before.sheets.first.pins)
    assert_equal "P", before.entries[2].pinned_supplement
    assert_equal "POINT (0.0 0.0)", before.entries[2].possible_geometries.first[:geometry].as_text

    assert_equal "Q", after.entries[3].pinned_supplement
    assert_nil after.entries[2].pinned_supplement
    assert after.entries[2].ambiguous?
    assert_equal "P2", after.entries[2].possible_geometries.first[:supplement]
    assert after.entries[2].unfilled_possible?
  end

  def test_current_report_no_longer_offers_the_withdrawn_geometry
    now = load_package("withdrawn").report_at(nil)

    assert now.conflict_free?
    assert_equal "P2", now.entries[2].pinned_supplement
    assert_equal "POINT (0.0 2.0)", now.entries[2].possible_geometries.first[:geometry].as_text
    refute now.entries[2].possible_geometries.any? { |entry| entry[:supplement] == "P" }
  end

  def test_late_sheet_can_replace_the_withdrawn_supplement
    report = load_package("withdrawn").report_at(Time.new(2026, 12, 5, 19, 0, 0, "+08:00"))

    refute report.conflicts?
    assert report.sheets.first.valid?
    assert report.sheets.last.valid?
    assert_equal({ "P2" => ["P-7", 3], "Q" => ["P-7", 4] }, report.sheets.last.pins)
    assert_equal "P2", report.entries[2].pinned_supplement
    assert_equal "POINT (0.0 2.0)", report.entries[2].possible_geometries.first[:geometry].as_text
    assert_equal "Q", report.entries[3].pinned_supplement
  end

  def test_sheet_issued_after_withdrawal_that_insists_on_withdrawn_supplement_is_superseded
    archive = load_package("withdrawn")
    archive.add_sheet(RGeo::GeoJSON::SignOffSheet.new(
      name: "late correction",
      issued_at: Time.new(2026, 12, 5, 12, 0, 0, "+08:00"),
      area: "north",
      confirmations: { ["P-7", 3] => "P" }
    ))

    report = archive.report_at(Time.new(2026, 12, 5, 13, 0, 0, "+08:00"))

    refute report.conflicts?
    assert_equal "late correction", report.sheets.last.sheet.name
    assert report.sheets.last.superseded?
  end

  def test_archive_never_borrows_geometry_from_a_sibling_feature
    archive = load_package("consistent")
    pending = archive.occurrences[2]

    isolated = RGeo::GeoJSON::Archive.new([pending.feature], geo_factory: @geo_factory)
    report = isolated.report_at(nil)

    assert_equal 1, report.entries.size
    assert report.entries.first.unfilled?
    assert_nil report.entries.first.source_geometry
    assert_equal "P-7 outline", report.entries.first.properties["name"]
  end

  def test_confirmations_pin_only_geometry_actually_seen
    archive = RGeo::GeoJSON::Archive.new(
      File.read(File.join(PACKAGE_ROOT, "conflict", "directory.geojson")),
      geo_factory: @geo_factory
    )
    archive.add_supplement(RGeo::GeoJSON::Supplement.from_geojson(
      label: "P", id: "P-7", geometry: point_geometry('{"type":"Point","coordinates":[0,0]}'),
      candidates: [],
      issued_at: Time.new(2026, 12, 5, 7, 0, 0, "+08:00"),
      geo_factory: @geo_factory
    ))
    archive.add_supplement(RGeo::GeoJSON::Supplement.from_geojson(
      label: "Q", id: "P-7", geometry: point_geometry('{"type":"Point","coordinates":[1,0]}'),
      candidates: [{ "crew" => "B" }],
      issued_at: Time.new(2026, 12, 5, 8, 0, 0, "+08:00"),
      geo_factory: @geo_factory
    ))
    archive.add_sheet(RGeo::GeoJSON::SignOffSheet.new(
      name: "morning",
      issued_at: Time.new(2026, 12, 5, 9, 0, 0, "+08:00"),
      area: "north",
      delivered_count: 1,
      confirmations: { ["P-7", 4] => [0.0, 0.0] }
    ))

    morning = archive.report_at(Time.new(2026, 12, 5, 9, 0, 0, "+08:00"))
    assert morning.sheets.first.valid?
    assert_equal({ "P" => ["P-7", 4] }, morning.sheets.first.pins)
    assert morning.entries[3].geometry_determined?
    assert_equal "POINT (0.0 0.0)", morning.entries[3].possible_geometries.first[:geometry].as_text
    assert morning.entries[2].unfilled?
  end

  def test_history_is_append_only
    archive = load_package("withdrawn")
    history = archive.history

    assert_equal 6, history.size
    assert_equal 3, history.count { |event| event[:kind] == :supplement }
    assert_equal 2, history.count { |event| event[:kind] == :sheet }
    assert_equal 1, history.count { |event| event[:kind] == :withdrawal }
  end

  def test_report_at_does_not_mutate_archive
    archive = load_package("consistent")

    first = archive.report_at(nil)
    second = archive.report_at(nil)

    assert_equal first.entries.map(&:status), second.entries.map(&:status)
    assert_equal 2, archive.supplements.size
    assert_equal 4, archive.occurrences.size
  end
end
