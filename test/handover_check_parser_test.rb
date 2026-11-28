require "minitest/autorun"
require_relative "../lib/pgsync"

class HandoverCheckParserTest < Minitest::Test
  COLUMNS = %w[receipt_store_id receipt_no s1_id s2_id s3_id]

  def test_num_nulls_max_one
    hard, max_null = PgSync::Handover::CheckParser.parse("CHECK (num_nulls(s1_id, s2_id, s3_id) <= 1)", COLUMNS)
    assert_empty hard
    assert_equal [{columns: %w[s1_id s2_id s3_id], max: 1}], max_null
  end

  def test_num_nonnulls_complete_is_hard_group
    hard, max_null = PgSync::Handover::CheckParser.parse("CHECK (num_nonnulls(receipt_store_id, receipt_no) >= 2)", COLUMNS)
    assert_includes hard, %w[receipt_store_id receipt_no]
  end

  def test_is_not_null_pair_is_hard_group
    hard, = PgSync::Handover::CheckParser.parse("CHECK (receipt_store_id IS NOT NULL AND receipt_no IS NOT NULL)", COLUMNS)
    assert_includes hard, %w[receipt_store_id receipt_no]
  end

  def test_ignores_unknown_columns
    hard, max_null = PgSync::Handover::CheckParser.parse("CHECK (num_nulls(s1_id, mystery) <= 1)", COLUMNS)
    assert_empty hard
    assert_empty max_null
  end

  def test_num_nonnulls_partial_becomes_max_null
    hard, max_null = PgSync::Handover::CheckParser.parse("CHECK (num_nonnulls(s1_id, s2_id, s3_id) >= 2)", COLUMNS)
    assert_empty hard
    assert_equal [{columns: %w[s1_id s2_id s3_id], max: 1}], max_null
  end
end
