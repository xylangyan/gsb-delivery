# frozen_string_literal: true

require_relative "test_helper"

class DiagnosisTest < Minitest::Test
  def test_diagnosis_finds_order_independent_B_D_collision_and_canonical_cause
    wo = load_fixture("gsb1109-60178.json")
    diagnosis = Dispatch::Diagnosis.new(wo).run_standard_trials

    collision = diagnosis.collisions.first
    assert_equal "plan (2).tar.gz", collision.signed_path
    assert_equal "B", collision.file_item_id
    assert_equal "D", collision.directory_item_id
    assert_equal :implicit_parent, collision.relation

    cause = diagnosis.headline_cause
    assert_equal "plan (2).tar.gz", cause[:signed_path]
    assert_equal "B", cause[:first_write_item_id]
    assert_equal "plan (2).tar.gz", cause[:first_write_hit]
    assert_equal :file, cause[:first_write_role]
    assert_equal "D", cause[:blocked_item_id]
    assert_includes cause[:cause], "DirectoryClobbersFile"
  end

  def test_reversed_order_cause_names_D_as_directory_first_writer_and_B_displacement
    wo = load_fixture("gsb1109-60178.json")
    diagnosis = Dispatch::Diagnosis.new(wo).run_standard_trials

    reversed = diagnosis.trials.find { |trial| trial.label.include?("D 先于 B") }
    assert_equal %w[A C D B], reversed.sequence
    b_result = reversed.receipt_results.find { |result| result[:item_id] == "B" }
    assert_equal "plan (3).tar.gz", b_result[:actual_hit]
    assert !b_result[:readable]

    acbd = diagnosis.trials.find { |trial| trial.label.include?("推荐序") }
    d_result = acbd.receipt_results.find { |result| result[:item_id] == "D" }
    assert !d_result[:readable]
    blocking = acbd.replay.events.find { |event| event.item_id == "D" }
    assert blocking.rejected?
    assert_equal "B", blocking.clash_occupant
  end

  def test_approval_order_trial_shows_AB_stealing_plan_1_and_C_failure
    wo = load_fixture("gsb1109-60178.json")
    diagnosis = Dispatch::Diagnosis.new(wo).run_standard_trials
    approval = diagnosis.trials.first

    assert_equal %w[A B C D], approval.sequence
    c_event = approval.replay.events.find { |event| event.item_id == "C" }
    assert c_event.rejected?
    assert_equal "plan (1).tar.gz", c_event.clash_path
    assert_equal "B", c_event.clash_occupant
    b_result = approval.receipt_results.find { |result| result[:item_id] == "B" }
    assert_equal "plan (1).tar.gz", b_result[:actual_hit]
  end
end
