# frozen_string_literal: true

require "test_helper"
require "json"

class PublicSuffix::ArchiveTest < Minitest::Test

  def setup
    @versions = [
      {
        id: "v-2025-06", public_rules: ["com"],
        private_rules: ["*.svc.example.com", "!root.svc.example.com"],
        effective_from: "2025-01-01", effective_to: "2025-06-30",
      },
      {
        id: "v-2025-07", public_rules: ["com"],
        private_rules: ["*.svc.example.com"],
        effective_from: "2025-07-01",
      },
    ]

    @observations = [
      { id: "A-1", host: "cdn.a.svc.example.com", count: 2, from: "2025-06-01", to: "2025-07-31" },
      { id: "A-2", host: "a.svc.example.com", count: 1, from: "2025-06-01", to: "2025-07-31" },
      { id: "A-3", host: "assets.root.svc.example.com", count: 3, from: "2025-06-01", to: "2025-07-31" },
    ]
  end

  def test_rule_set_classifies_actual_hosts
    rule_set = PublicSuffix::Archive.rule_set(
      public_rules: ["com"],
      private_rules: ["*.svc.example.com", "!root.svc.example.com"]
    )

    assert_equal "example.com", rule_set.classify("cdn.a.svc.example.com").platform
    assert_equal "cdn.a.svc.example.com", rule_set.classify("cdn.a.svc.example.com").tenant
    assert_equal "*.svc.example.com", rule_set.classify("cdn.a.svc.example.com").private_rule

    assert_equal "root.svc.example.com", rule_set.classify("assets.root.svc.example.com").tenant
    assert_equal "!root.svc.example.com", rule_set.classify("assets.root.svc.example.com").private_rule

    unresolved = rule_set.classify("a.svc.example.com")
    assert_equal "example.com", unresolved.platform
    assert_nil unresolved.tenant
    assert_equal :unresolved_tenant, unresolved.status
  end

  def test_platform_is_certain_under_both_versions
    report = PublicSuffix::Archive.audit(versions: @versions, observations: @observations)

    assert report.feasible?
    assert_equal 6, report.platform_counts.fetch("example.com")[:range].first
    assert_equal 6, report.platform_counts.fetch("example.com")[:range].last
  end

  def test_tenants_without_a_receipt_have_a_range
    report = PublicSuffix::Archive.audit(versions: @versions, observations: @observations)

    assert_equal 2, report.tenants.fetch("cdn.a.svc.example.com")[:range].first
    assert_equal 2, report.tenants.fetch("cdn.a.svc.example.com")[:range].last

    root = report.tenants.fetch("root.svc.example.com")[:range]
    assets = report.tenants.fetch("assets.root.svc.example.com")[:range]
    assert_equal 0..3, root
    assert_equal 0..3, assets

    unresolved = report.unresolved.fetch("*.svc.example.com")[:range]
    assert_equal 1..1, unresolved
  end

  def test_same_date_receipt_forces_one_rule_version
    receipt = { id: "R-1", kind: :same_date, members: ["A-1", "A-2", "A-3"] }
    report = PublicSuffix::Archive.audit(
      versions: @versions, observations: @observations, receipts: [receipt]
    )

    assert report.feasible?
    report.witnesses.each do |witness|
      versions = %w[A-1 A-2 A-3].map { |id| witness.to_h.fetch(id).fetch("version") }
      assert_equal 1, versions.uniq.size, "receipt members must share one complete rule version"
    end

    assert_equal 0..3, report.tenants.fetch("root.svc.example.com")[:range]
    assert_equal 0..3, report.tenants.fetch("assets.root.svc.example.com")[:range]
  end

  def test_date_proof_converges_the_shared_decision
    receipt = { id: "R-1", kind: :same_date, members: ["A-1", "A-2", "A-3"] }
    report = PublicSuffix::Archive.audit(
      versions: @versions, observations: @observations,
      receipts: [receipt], date_proofs: { "A-3" => "2025-06-10" }
    )

    assert report.feasible?
    assert_equal 1, report.witnesses.size
    assert_equal 3..3, report.tenants.fetch("root.svc.example.com")[:range]
    assert_equal 1..1, report.unresolved.fetch("*.svc.example.com")[:range]
  end

  def test_reopen_keeps_the_original_explanation
    receipt = { id: "R-1", kind: :same_date, members: ["A-1", "A-2", "A-3"] }
    original = PublicSuffix::Archive.audit(
      versions: @versions, observations: @observations, receipts: [receipt]
    )

    reopened = original.reopen
    assert_equal original.witnesses.size, reopened.witnesses.size
    assert_equal original.platform_counts, reopened.platform_counts
    assert_equal original.tenants, reopened.tenants
  end

  def test_second_platform_changes_with_the_same_receipt
    versions = [
      {
        id: "v-2025-06", public_rules: ["com"],
        private_rules: ["*.svc.example.com", "!root.svc.example.com", "*.svc.depot.example.com", "!root.svc.depot.example.com"],
        effective_from: "2025-01-01", effective_to: "2025-06-30",
      },
      {
        id: "v-2025-07", public_rules: ["com"],
        private_rules: ["*.svc.example.com", "*.svc.depot.example.com"],
        effective_from: "2025-07-01",
      },
    ]
    observations = @observations + [
      { id: "B-1", host: "assets.root.svc.depot.example.com", count: 4, from: "2025-06-01", to: "2025-07-31" },
    ]
    receipt = { id: "R-1", kind: :same_date, members: ["A-3", "B-1"] }

    report = PublicSuffix::Archive.audit(versions: versions, observations: observations, receipts: [receipt])

    assert report.feasible?
    report.witnesses.each do |witness|
      a = witness.to_h.fetch("A-3")
      b = witness.to_h.fetch("B-1")
      assert_equal a.fetch("version"), b.fetch("version")
    end

    assert_equal 0..3, report.tenants.fetch("root.svc.example.com")[:range]
    assert_equal 0..4, report.tenants.fetch("root.svc.depot.example.com")[:range]
  end

  def test_endpoints_carry_full_batch_witnesses
    report = PublicSuffix::Archive.audit(versions: @versions, observations: @observations)

    endpoint = report.endpoints.find { |entry| entry[:label] == "root.svc.example.com" }
    refute_nil endpoint
    assert_equal 0..3, endpoint[:range]
    refute_nil endpoint[:witness]
    refute_nil endpoint[:witness_max]

    [endpoint[:witness], endpoint[:witness_max]].each do |witness|
      assert_equal @observations.map { |obs| obs[:id] }.sort, witness.to_h.keys.sort
    end
  end

  def test_order_receipt_rejects_an_otherwise_possible_assignment
    receipts = [
      { id: "R-same", kind: :same_date, members: ["A-1", "A-3"] },
      { id: "R-before", kind: :before, earlier: "A-1", later: "A-3" },
    ]

    report = PublicSuffix::Archive.audit(
      versions: @versions, observations: @observations, receipts: receipts
    )

    refute report.feasible?
    conflict = report.conflict_details
    assert_equal "order", conflict.fetch("reason")
    assert_equal ["R-same", "R-before"].sort,
                 (conflict.fetch("receipts") + ["R-same"]).uniq.sort
    assert_equal "A-1", conflict.fetch("observations").first
  end

  def test_before_receipt_orders_dates_within_the_window
    receipts = [{ id: "R-before", kind: :before, earlier: "A-1", later: "A-3" }]
    report = PublicSuffix::Archive.audit(
      versions: @versions, observations: @observations, receipts: receipts
    )

    assert report.feasible?
    report.witnesses.each do |witness|
      first = witness.date_of("A-1")
      last  = witness.date_of("A-3")
      assert first < last
    end
  end

  def test_unbounded_window_needs_a_date_proof
    observations = [
      { id: "A-1", host: "cdn.a.svc.example.com", count: 2 },
    ]
    versions = [{ id: "v-open", public_rules: ["com"], private_rules: ["*.svc.example.com"] }]

    error = assert_raises(PublicSuffix::Archive::Error) do
      PublicSuffix::Archive.audit(versions: versions, observations: observations)
    end
    assert_match(/bounded occurrence date/, error.message)

    report = PublicSuffix::Archive.audit(
      versions: versions, observations: observations, date_proofs: { "A-1" => "2025-08-01" }
    )
    assert report.feasible?
    assert_equal "v-open", report.witnesses.first.to_h.fetch("A-1").fetch("version")
  end

  def test_unrecognized_and_public_only_are_separate
    observations = [
      { id: "C-1", host: "unlisted.example.tld", count: 5, from: "2025-06-01", to: "2025-07-31" },
      { id: "C-2", host: "example.com", count: 7, from: "2025-06-01", to: "2025-07-31" },
    ]

    report = PublicSuffix::Archive.audit(versions: @versions, observations: observations)

    assert report.feasible?
    assert_equal 5..5, report.unrecognized.fetch("unrecognized")[:range]
    assert_equal 7..7, report.public_only.fetch("example.com")[:range]
    assert_equal 7..7, report.platform_counts.fetch("example.com")[:range]
  end

  def test_case_and_trailing_dot_are_normalized
    rule_set = PublicSuffix::Archive.rule_set(
      public_rules: ["com"], private_rules: ["*.svc.example.com"]
    )

    upper = rule_set.classify("CDN.A.SVC.EXAMPLE.COM.")
    assert_equal "example.com", upper.platform
    assert_equal "cdn.a.svc.example.com", upper.tenant
  end

  def test_attributions_keep_each_original_record_once
    report = PublicSuffix::Archive.audit(versions: @versions, observations: @observations)

    attribution = report.attributions.fetch("A-3")
    assert_equal "assets.root.svc.example.com", attribution[:host]
    assert_equal 3, attribution[:count]
    assert_equal ["example.com"], attribution[:platform]
    assert_equal ["assets.root.svc.example.com", "root.svc.example.com"], attribution[:tenant].sort
    assert_equal ["tenant"], attribution[:status]
  end

  def test_batch_input_and_batch_receipt
    batches = {
      "batch-1" => {
        from: "2025-06-01", to: "2025-07-31",
        observations: [{ id: "A-1", host: "cdn.a.svc.example.com", count: 2 }],
      },
    }
    report = PublicSuffix::Archive.audit(
      versions: @versions, batches: batches,
      receipts: [{ id: "R-1", kind: :same_date, members: ["batch-1"] }]
    )

    assert report.feasible?
    assert_equal 2, report.tenants.fetch("cdn.a.svc.example.com")[:range].first
    assert_equal 2, report.tenants.fetch("cdn.a.svc.example.com")[:range].last
  end

  def test_snapshot_roundtrips_through_json
    receipt = { id: "R-1", kind: :same_date, members: ["A-1", "A-2", "A-3"] }
    report = PublicSuffix::Archive.audit(
      versions: @versions, observations: @observations,
      receipts: [receipt], date_proofs: { "A-3" => "2025-06-10" }
    )

    document = JSON.parse(JSON.generate(report.to_h))
    reopened = PublicSuffix::Archive::Report.from_snapshot(document.fetch("snapshot"))

    assert_equal report.witnesses.size, reopened.witnesses.size
    assert_equal report.platform_counts, reopened.platform_counts
    assert_equal report.tenants, reopened.tenants
  end

  def test_order_failure_names_the_contradicting_receipt
    versions = [
      { id: "v-open", public_rules: ["com"], private_rules: ["*.svc.example.com"], effective_from: "2025-07-01" },
    ]
    observations = [
      { id: "X", host: "cdn.a.svc.example.com", count: 1, from: "2025-07-10", to: "2025-07-10" },
      { id: "Y", host: "cdn.b.svc.example.com", count: 1, from: "2025-07-10", to: "2025-07-10" },
    ]
    report = PublicSuffix::Archive.audit(
      versions: versions, observations: observations,
      receipts: [{ id: "ORD", kind: :before, earlier: "X", later: "Y" }]
    )

    refute report.feasible?
    conflict = report.conflict_details
    assert_equal "order", conflict.fetch("reason")
    assert_equal ["ORD"], conflict.fetch("receipts")
    assert_equal "X", conflict.fetch("observations").first
  end

  def test_reopen_keeps_old_report_after_a_new_rule_table_is_published
    old_report = PublicSuffix::Archive.audit(versions: @versions, observations: @observations)

    new_versions = [
      { id: "v-2025-08", public_rules: ["com"], private_rules: ["*.svc.example.com"], effective_from: "2025-08-01" },
    ]
    observations = @observations.map { |obs| obs.merge(to: "2025-08-31") }
    new_report = PublicSuffix::Archive.audit(versions: new_versions, observations: observations)

    assert new_report.feasible?
    assert_equal [3..3], [new_report.tenants.fetch("assets.root.svc.example.com")[:range]]

    reopened = old_report.reopen
    assert reopened.feasible?
    assert_equal old_report.witnesses.size, reopened.witnesses.size
    assert_equal 0..3, reopened.tenants.fetch("root.svc.example.com")[:range]
  end

  def test_an_observation_is_counted_once_per_witness
    report = PublicSuffix::Archive.audit(versions: @versions, observations: @observations)

    total = @observations.sum { |obs| obs[:count] }
    report.witnesses.each do |witness|
      attributed = witness.to_h.keys
      assert_equal @observations.map { |obs| obs[:id] }, attributed
    end

    sum = report.platform_counts.values.sum { |entry| entry[:range].last }
    assert_equal total, sum
  end

end
