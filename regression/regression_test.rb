#!/usr/bin/env ruby
# frozen_string_literal: true
#
# Classic Test::Unit wrapper around the offline inheritance regression.
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/regression_test.rb
#
# Every assertion failure carries the stable classifier code
# (C1_CHILD_LOST_PARENT_FORWARD_DECLARATION /
#  C2_DECLARATIONS_SHARE_ONE_ROUTE /
#  C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS) plus the recorded evidence, so a
# red run identifies which inheritance/route defect is present.  On the frozen
# Geocoder 1.8.6 snapshot the spec-encoding checks for the upgraded behaviour
# are expected to fail until the inheritance/options issue is fixed; the
# frozen-passing checks stay green.

require_relative 'lib/suite'

require 'test/unit'

class OrderInheritanceRegressionTest < Test::Unit::TestCase
  class << self
    def suite_result
      @suite_result ||= GsbRegression::Suite.new.run
    end
  end

  def result
    self.class.suite_result
  end

  def check(id)
    result[:checks].find { |candidate| candidate[:id] == id }
  end

  def assert_check_pass(id)
    candidate = check(id)
    assert_not_nil(candidate, "regression check missing: #{id}")
    assert_equal(
      'pass', candidate[:status],
      "FAIL #{id} [#{candidate[:code]}]\n" \
      "  #{candidate[:description]}\n" \
      "  expected: #{candidate[:expected].inspect}\n" \
      "  actual:   #{candidate[:actual].inspect}\n" \
      "  evidence: #{candidate[:evidence]}"
    )
  end

  # --- Parent: standalone forward declaration (passes on frozen) ----------

  def test_parent_forward_uses_chinese_nominatim_cn_and_writes_pickup
    assert_check_pass 'parent.route'
    assert_check_pass 'parent.marker'
    assert_check_pass 'parent.pickup_written'
    assert_check_pass 'parent.review_untouched'
    assert_check_pass 'parent.callback_scope'
  end

  # --- Audit child: inherited forward + verify reverse --------------------

  def test_audit_child_inherits_parent_forward_cn_n_cn
    assert_check_pass 'audit.forward_inherited'
  end

  def test_audit_reverse_sends_verify_coords_to_english_photon
    assert_check_pass 'audit.reverse_route_1'
    assert_check_pass 'audit.reverse_route_2'
    assert_check_pass 'audit.reverse_marker_1'
    assert_check_pass 'audit.reverse_marker_2'
  end

  def test_audit_reverse_writes_r_en_and_empty_keeps_it
    assert_check_pass 'audit.first_reverse_writes_r_en'
    assert_check_pass 'audit.empty_second_keeps_r_en'
  end

  def test_audit_pickup_columns_stay_31_121_and_verify_stay_30_120
    assert_check_pass 'audit.pickup_columns_final'
    assert_check_pass 'audit.verify_columns_untouched'
    assert_check_pass 'audit.reverse_callback_scope'
  end

  # --- Sibling: independent Japanese re-declaration -----------------------

  def test_sibling_japanese_nominatim_jp_is_independent
    assert_check_pass 'sibling.jp_route'
    assert_check_pass 'sibling.marker'
    assert_check_pass 'sibling.pickup_written'
    assert_check_pass 'sibling.review_untouched'
    assert_check_pass 'sibling.parent_declaration_independent'
    assert_check_pass 'sibling.callback_scope'
  end

  # --- Independence re-check after the sibling run -----------------------

  def test_independence_rechecks_parent_and_audit_routes
    assert_check_pass 'independence.parent_instance_untouched_by_sibling'
    assert_check_pass 'independence.audit_instance_untouched_by_sibling'
    assert_check_pass 'independence.parent_options_stable'
    assert_check_pass 'independence.audit_options_stable'
    assert_check_pass 'independence.japan_options_distinct'
    assert_check_pass 'independence.recheck_parent_route'
    assert_check_pass 'independence.recheck_audit_route'
    assert_check_pass 'independence.recheck_audit_address'
  end

  # --- Bidirectional declaration-order twins ------------------------------
  # Each defect class gets its own test method so a frozen red run reports
  # C2 (forward-first route hijack) and C3 (reverse-first pickup-coordinate
  # read) as separate failures instead of stopping at the first assertion.

  def test_twin_forward_first_follows_canonical_trace
    assert_check_pass 'twin_forward_first.step1_route'
    assert_check_pass 'twin_forward_first.step2_route'
    assert_check_pass 'twin_forward_first.step3_route'
    assert_check_pass 'twin_forward_first.final_snapshot'
  end

  def test_twin_reverse_first_follows_canonical_trace
    assert_check_pass 'twin_reverse_first.step1_route'
    assert_check_pass 'twin_reverse_first.step2_route'
    assert_check_pass 'twin_reverse_first.step3_route'
    assert_check_pass 'twin_reverse_first.final_snapshot'
  end

  def test_bidirectional_twins_have_identical_traces
    assert_check_pass 'twin.declaration_order_equivalent'
  end

  # --- The classifier must distinguish the three defect classes -------------

  def test_classifier_distinguishes_c1_c2_c3
    probes = result[:classifier_probes]
    assert_equal 3, probes.size
    probes.each do |probe|
      assert(
        probe[:ok],
        "classifier probe #{probe[:probe]} failed: expected #{probe[:expected_code]}, " \
        "got #{probe[:actual_codes].inspect}"
      )
    end
    assert result[:summary][:classifier_self_discrimination_ok]
  end

  # --- Artifact completeness: every scenario recorded provider/query/
  #     callback result/final columns and never touched the network --------

  def test_every_scenario_records_full_trace
    result[:scenarios].each do |scenario|
      assert_operator scenario[:calls].size, :>, 0,
                     "#{scenario[:id]} recorded no double calls"
      scenario[:steps].each do |step|
        assert step.key?(:snapshot_after), "#{scenario[:id]} step #{step[:label]} missing snapshot"
      end
      assert scenario.key?(:final), "#{scenario[:id]} missing final snapshot"
      assert scenario.key?(:options), "#{scenario[:id]} missing options record"
    end
  end
end

if __FILE__ == $PROGRAM_NAME
  require 'test/unit/ui/console/testrunner'

  test_suite = Test::Unit::TestSuite.new('OrderInheritanceRegression')
  test_suite << OrderInheritanceRegressionTest.suite
  test_result = Test::Unit::UI::Console::TestRunner.run(test_suite)
  exit(test_result.passed? ? 0 : 1)
end
