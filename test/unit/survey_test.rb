# encoding: utf-8
require 'test_helper'
require 'tmpdir'

class SurveyTest < GeocoderTestCase
  DOSSIER_PATH = File.join("test", "fixtures", "survey", "coastal_dossier.json")

  def setup
    @dossier = Geocoder::Survey::Dossier.load_file(DOSSIER_PATH)
    @linear = @dossier.devices.find { |device| device.calibration == :linear }
    @spherical = @dossier.devices.find { |device| device.calibration == :spherical }
  end

  # --- device generations -------------------------------------------------

  def test_device_rejects_unknown_calibration
    assert_raise(Geocoder::Survey::UnknownDeviceError) do
      Geocoder::Survey::Device.new("gen-x", :astrolabe)
    end
  end

  def test_device_generations_disagree_across_date_line
    west = Geocoder::Survey::Origin.new(
      :id => "w", :place_id => "w", :coordinates => [0.0, 179.0], :device => @linear)
    east = Geocoder::Survey::Origin.new(
      :id => "e", :place_id => "e", :coordinates => [0.0, -179.0], :device => @linear)

    assert_equal "W", @linear.octant(west, east)
    assert_equal "E", @spherical.octant(west, east)
  end

  # --- receipts and journals ----------------------------------------------

  def test_receipt_validates_octants_and_records_back_look
    receipt = Geocoder::Survey::Receipt.new(
      :id => "x", :journal_id => "J1", :sequence => 1,
      :from_place => "A", :to_place => "B", :octant => "N", :back_octant => "S")
    assert receipt.looks_back?
    assert_equal [["A", "B"], ["B", "A"]], receipt.pairs

    assert_raise(Geocoder::Survey::SurveyError) do
      Geocoder::Survey::Receipt.new(
        :id => "y", :journal_id => "J1", :sequence => 2,
        :from_place => "A", :to_place => "B", :octant => "NORTH")
    end
  end

  def test_journal_rejects_foreign_receipt
    journal = Geocoder::Survey::Journal.new(:id => "J9")
    receipt = Geocoder::Survey::Receipt.new(
      :id => "r", :journal_id => "J1", :sequence => 1,
      :from_place => "A", :to_place => "B", :octant => "E")
    assert_raise(Geocoder::Survey::SurveyError) { journal.add(receipt) }
  end

  # --- origin registry -----------------------------------------------------

  def test_registry_keeps_every_origin_under_shared_display_coordinates
    assert_equal ["B1", "B3"],
      @dossier.registry.display_groups.flatten.map(&:id).sort
    assert_equal [[0.0, -179.0], [0.0, -179.0]],
      @dossier.registry.display_groups.flatten.map(&:coordinates)
    assert_equal ["atoll-survey-1884", "replica-log-1885"],
      @dossier.registry.display_groups.flatten.map(&:source).sort
  end

  def test_registry_lookup_errors_are_specific
    assert_raise(Geocoder::Survey::UnknownOriginError) { @dossier.registry["nope"] }
    assert_raise(Geocoder::Survey::UnknownPlaceError) { @dossier.registry.for_place("nowhere") }
  end

  # --- frozen ledger -------------------------------------------------------

  def test_frozen_ledger_holds_historical_result_without_reducing_bearing
    ledger = @dossier.ledger
    assert ledger.frozen?("B", "A")
    assert_equal "grand-independent-roll-1887", ledger.lookup("B", "A")[:source]
    assert_raise(Geocoder::Survey::MissingLedgerEntryError) { ledger.lookup("A", "B") }
  end

  # --- native, pre-correction audit ---------------------------------------

  def test_native_trip_is_jointly_infeasible_but_each_journal_is_explainable
    report = @dossier.audit!("native")
    assert !report.feasible?
    assert report.journal_status.all? { |status| status[:explainable] }
  end

  def test_native_audit_witnesses_the_two_conflicting_receipts
    report = @dossier.audit!("native")
    witness = report.witness
    assert_equal ["r3", "r6"], witness.core_receipt_ids.sort
    assert witness.retained_loop, "the closed loop must be retained"
    assert @dossier.route.closed_loop?
    assert @dossier.route.revisits?
  end

  def test_witness_quotes_actual_recomputed_road_segments
    report = @dossier.audit!("native")
    r6 = report.witness.reasons.find { |reason| reason[:receipt] == "r6" }
    linear_attempt = r6[:attempts].find { |attempt| attempt[:device] == "dev-lin" }
    spherical_attempt = r6[:attempts].find { |attempt| attempt[:device] == "dev-sph" }
    assert linear_attempt[:matches]
    assert !spherical_attempt[:matches]
    assert_equal "SW", spherical_attempt[:recomputed_octant]
    assert_equal [11.0, -179.5], spherical_attempt[:from_coordinates]
    assert_equal [10.0, 179.5], spherical_attempt[:to_coordinates]
    assert_equal "reef-buoy", spherical_attempt[:source]
  end

  def test_frozen_leg_is_not_recomputed_and_matches_history
    report = @dossier.audit!("native")
    assert report.frozen_consistent?
    frozen = report.frozen_checks.first
    assert_equal "r5", frozen[:receipt]
    assert_equal "E", frozen[:historical_octant]
    assert !report.evaluations.key?("r5"), "frozen legs must not enter recomputation"
    j3 = report.journal_status.find { |status| status[:journal] == "J3" }
    assert j3[:fully_frozen]
  end

  def test_back_look_mismatch_invalidates_an_otherwise_matching_leg
    office = Geocoder::Survey::BearingOffice.new(
      :devices => [@linear], :origins => @dossier.registry)
    a1 = @dossier.registry["A1"]
    b1 = @dossier.registry["B1"]
    explanation = office.recompute(@linear, a1, b1)

    good = Geocoder::Survey::Receipt.new(:id => "g", :journal_id => "J1",
      :sequence => 9, :from_place => "A", :to_place => "B",
      :octant => "W", :back_octant => "E")
    bad = Geocoder::Survey::Receipt.new(:id => "b", :journal_id => "J1",
      :sequence => 9, :from_place => "A", :to_place => "B",
      :octant => "W", :back_octant => "N")

    assert explanation.bind(good).matches?
    bound = explanation.bind(bad)
    assert !bound.matches?
    assert_include bound.mismatches.map(&:first), :back_octant
  end

  def test_evidence_table_preserves_same_coordinate_origin_choices
    report = @dossier.audit!("native")
    r4_origins = report.evaluations["r4"].select { |row| row[:matches] }.map { |row|
      [row[:device], row[:from_origin], row[:to_origin]]
    }
    assert_include r4_origins, ["dev-lin", "D1", "B1"]
    assert_include r4_origins, ["dev-lin", "D1", "B3"]
  end

  # --- correction ----------------------------------------------------------

  def test_correction_opens_a_full_spherical_explanation
    pre = @dossier.audit!("pre-correction")
    assert !pre.feasible?

    corrected = @dossier.apply_correction(@dossier.corrections.first)
    post = corrected.audit!("post-correction")

    assert post.feasible?
    assert_equal 1, post.solutions.size
    solution = post.solutions.first
    assert_equal "dev-sph", solution.device.id
    assert solution.display_consistent?
    chosen = solution.choices.transform_values { |explanation|
      [explanation.from_origin.id, explanation.to_origin.id]
    }
    assert_equal ["C1", "D2"], chosen["r2"]
    assert_equal ["D2", "C1"], chosen["r6"]
  end

  def test_pre_correction_report_and_native_origins_are_kept
    @dossier.audit!("pre-correction")
    corrected = @dossier.apply_correction(@dossier.corrections.first)
    corrected.audit!("post-correction")

    assert !corrected.report("pre-correction").feasible?
    assert corrected.report("post-correction").feasible?
    assert_include corrected.registry.all.map(&:id), "D1"
    assert_include corrected.registry.all.map(&:id), "D2"
  end

  def test_correction_only_touches_its_segment
    correction = @dossier.corrections.first
    receipt_r1 = @dossier.journals.flat_map(&:receipts).find { |r| r.id == "r1" }
    assert !correction.affects?(receipt_r1)
  end

  # --- reopening a receipt -------------------------------------------------

  def test_reopen_recomputes_under_the_same_device_calibration
    explanation = @dossier.reopen("dev-sph", "D1", "C1")
    assert_equal "SW", explanation.octant
    assert_in_delta 224.6085, explanation.bearing, 0.001

    corrected = @dossier.apply_correction(@dossier.corrections.first)
    reopened = corrected.reopen("dev-sph", "D2", "C1")
    assert_equal "E", reopened.octant
    assert_equal "reef-buoy", reopened.to_origin.source
  end

  # --- serialization -------------------------------------------------------

  def test_dossier_round_trips_through_json_report
    @dossier.audit!("native")
    path = File.join(Dir.mktmpdir, "report.json")
    @dossier.save_json(path)
    parsed = JSON.parse(File.read(path))
    assert_equal "coastal-survey-1888", parsed["id"]
    assert_equal false, parsed["reports"].first["report"]["feasible"]
  end

  def test_minimal_core_shrinks_to_the_single_impossible_receipt
    device = Geocoder::Survey::Device.new("only", :linear)
    registry = Geocoder::Survey::OriginRegistry.new([
      Geocoder::Survey::Origin.new(:id => "P1", :place_id => "P",
        :coordinates => [40.0, -75.0], :device => device),
      Geocoder::Survey::Origin.new(:id => "Q1", :place_id => "Q",
        :coordinates => [41.0, -74.0], :device => device)
    ])
    good = Geocoder::Survey::Receipt.new(:id => "good", :journal_id => "J",
      :sequence => 1, :from_place => "P", :to_place => "Q", :octant => "NE")
    impossible = Geocoder::Survey::Receipt.new(:id => "impossible", :journal_id => "J",
      :sequence => 2, :from_place => "P", :to_place => "Q", :octant => "S")
    journal = Geocoder::Survey::Journal.new(:id => "J", :receipts => [good, impossible])
    route = Geocoder::Survey::Route.new(:id => "rt", :legs => [
      { :journal_id => "J", :sequence => 1, :from_place => "P", :to_place => "Q" },
      { :journal_id => "J", :sequence => 2, :from_place => "P", :to_place => "Q" }
    ])

    report = Geocoder::Survey::Audit.new(
      :devices => [device], :journals => [journal],
      :registry => registry, :route => route).run

    assert !report.feasible?
    assert_equal ["impossible"], report.witness.core_receipt_ids
  end

  # --- independently feasible dossier -------------------------------------

  def test_audit_enumerates_one_solution_per_device_when_both_hold
    linear = Geocoder::Survey::Device.new("L", :linear)
    spherical = Geocoder::Survey::Device.new("S", :spherical)
    origins = Geocoder::Survey::OriginRegistry.new([
      Geocoder::Survey::Origin.new(:id => "P1", :place_id => "P",
        :coordinates => [40.0, -75.0], :device => linear),
      Geocoder::Survey::Origin.new(:id => "Q1", :place_id => "Q",
        :coordinates => [41.0, -74.0], :device => linear)
    ])
    receipt = Geocoder::Survey::Receipt.new(:id => "t1", :journal_id => "J",
      :sequence => 1, :from_place => "P", :to_place => "Q", :octant => "NE")
    journal = Geocoder::Survey::Journal.new(:id => "J", :receipts => [receipt])
    route = Geocoder::Survey::Route.new(:id => "rt",
      :legs => [{ :journal_id => "J", :sequence => 1, :from_place => "P", :to_place => "Q" }])

    report = Geocoder::Survey::Audit.new(
      :devices => [linear, spherical], :journals => [journal],
      :registry => origins, :route => route).run

    assert report.feasible?
    assert_equal ["L", "S"], report.solutions.map { |solution| solution.device.id }.sort
    assert report.solutions.all? { |solution| solution.complete?([receipt]) }
    assert_nil report.witness
  end
end
