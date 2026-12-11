# frozen_string_literal: true

require "test_helper"

class ReleaseModelTest < Minitest::Test

  def test_rule_spec_accepts_alias_hashes_and_coerces_cost
    spec = PublicSuffix::Release::RuleSpec.coerce(
      "rule" => "*.example.com", "fee" => "7", "scope" => "internal",
      "approved" => "yes", "source" => "hosting-x", "id" => "r1"
    )

    assert_equal "r1", spec.id
    assert_equal "*.example.com", spec.pattern
    assert_equal :wildcard, spec.kind
    assert_equal "example.com", spec.key
    assert_equal PublicSuffix::Release::PRIVATE, spec.section
    assert_equal 7, spec.cost
    assert spec.approved?
    assert spec.private?
    assert spec.visible_in?(PublicSuffix::Release::PRIVATE)
    refute spec.visible_in?(PublicSuffix::Release::PUBLIC)
  end

  def test_rule_spec_defaults_and_unapproved
    spec = PublicSuffix::Release::RuleSpec.new(pattern: "com", cost: 3)
    assert_equal PublicSuffix::Release::PUBLIC, spec.section
    assert_equal 3, spec.cost
    assert spec.approved?
    assert_equal :normal, spec.kind
    assert_equal "com", spec.rule_text

    dropped = PublicSuffix::Release::RuleSpec.coerce(pattern: "old.example", approved: "false")
    refute dropped.approved?
  end

  def test_rule_spec_rejects_bad_cost
    assert_raises(ArgumentError) do
      PublicSuffix::Release::RuleSpec.new(pattern: "com", cost: "free")
    end
    assert_raises(ArgumentError) do
      PublicSuffix::Release::RuleSpec.new(pattern: "com", cost: -1)
    end
  end

  def test_caliber_aliases
    assert_equal PublicSuffix::Release::PUBLIC, PublicSuffix::Release.normalize_caliber("ICANN")
    assert_equal PublicSuffix::Release::PUBLIC, PublicSuffix::Release.normalize_caliber("public_only")
    assert_equal PublicSuffix::Release::PRIVATE, PublicSuffix::Release.normalize_caliber("internal")
    assert_equal [PublicSuffix::Release::PUBLIC, PublicSuffix::Release::PRIVATE],
                 PublicSuffix::Release.calibers_for("both")
  end

  def test_signoff_row_normalizes_and_matches_receipt
    row = PublicSuffix::Release::SignOffRow.new(
      host: "  Www.Example.COM. ", caliber: "public",
      suffix: "com", domain: "example.com", registrable: true
    )
    assert_equal "www.example.com", row.host
    assert row.matches_receipt?(
      PublicSuffix::Release::Receipt.new(
        raw_host: "Www.Example.COM. ", host: "www.example.com", caliber: :public,
        suffix: "com", domain: "example.com", registrable: true, status: :registrable
      )
    )

    rejection = PublicSuffix::Release::SignOffRow.new(
      host: "c.mm", caliber: :public, suffix: "c.mm", domain: nil, registrable: false
    )
    refute rejection.matches_receipt?(
      PublicSuffix::Release::Receipt.new(
        raw_host: "c.mm", host: "c.mm", caliber: :public, suffix: "c.mm",
        domain: "c.mm", registrable: true, status: :registrable
      )
    )
  end

  def test_signoff_both_expands_into_two_caliber_rows
    rows = PublicSuffix::Release::SignOffRow.expand_all([
      { host: "a.example", caliber: "both", suffix: "example", domain: "a.example", registrable: true }
    ])
    assert_equal 2, rows.size
    assert_equal [:public, :private], rows.map(&:caliber)
    assert_equal [0, 1], rows.map(&:index)
  end

  def test_invalid_leading_dot_row_is_flagged
    row = PublicSuffix::Release::SignOffRow.new(host: ".com", caliber: :public)
    assert row.invalid_input?
    assert_equal "com", row.host
    refute row.registrable
  end

  def test_receipt_to_h_contains_contract_fields
    receipt = PublicSuffix::Release::Receipt.new(
      raw_host: "x.ck", host: "x.ck", caliber: :public, suffix: "ck",
      domain: "x.ck", registrable: true, status: :registrable, rule_text: "ck"
    )
    hash = receipt.to_h
    assert_equal "x.ck", hash["host"]
    assert_equal "ck", hash["suffix"]
    assert_equal "x.ck", hash["registrable_domain"]
    assert hash["registrable"]
    assert_equal "ck", hash["rule"]
    assert receipt.to_json.include?('"registrable":true')
  end

end
