# frozen_string_literal: true

require "test_helper"
require "stringio"
require "marcel/loan_manifest"

class Marcel::LoanManifestTest < Marcel::TestCase
  CardTypes = Marcel::LoanManifest::CardTypes

  def setup
    CardTypes.register!
  end

  def attachment
    StringIO.new(CardTypes::MAGIC.dup)
  end

  def detect(io, name, declared_type = nil)
    io.rewind
    if declared_type.nil?
      Marcel::MimeType.for(io, name: name)
    else
      Marcel::MimeType.for(io, name: name, declared_type: declared_type)
    end
  end

  test "sniffs the base card type and keeps review and scan as disjoint subclasses" do
    assert_equal CardTypes::CARD, Marcel::MimeType.for(attachment)

    assert Marcel::Magic.child?(CardTypes::REVIEW, CardTypes::CARD)
    assert Marcel::Magic.child?(CardTypes::SCAN, CardTypes::CARD)
    refute Marcel::Magic.child?(CardTypes::REVIEW, CardTypes::SCAN)
    refute Marcel::Magic.child?(CardTypes::SCAN, CardTypes::REVIEW)

    assert Marcel::Magic.child?(CardTypes::BOTH, CardTypes::REVIEW)
    assert Marcel::Magic.child?(CardTypes::BOTH, CardTypes::SCAN)
  end

  test "registers the synthetic extensions against the local taxonomy" do
    assert_equal CardTypes::SCAN, Marcel::MimeType.for(extension: "scan")
    assert_equal CardTypes::SCAN, Marcel::MimeType.for(extension: "probe")
    assert_equal CardTypes::BOTH, Marcel::MimeType.for(extension: "both")
    assert_equal CardTypes::REVIEW, Marcel::MimeType.for(extension: "review")
  end

  test "scan and probe names read review at the archive port and scan at the loan port" do
    %w(scan probe).each do |extension|
      name = "L.#{extension}"

      assert_equal CardTypes::REVIEW, detect(attachment, name, CardTypes::REVIEW)
      assert_equal CardTypes::SCAN, detect(attachment, name)
    end
  end

  test "the both name narrows to the joint type at both ports" do
    assert_equal CardTypes::BOTH, detect(attachment, "x.both", CardTypes::REVIEW)
    assert_equal CardTypes::BOTH, detect(attachment, "x.both")

    review_port = Marcel::LoanManifest::Port.new(
      name: "archive", source: :declared, required_type: CardTypes::REVIEW, mode: :exact
    )
    refute review_port.accepts?(CardTypes::BOTH)
    assert review_port.accepts?(CardTypes::REVIEW)

    child_port = Marcel::LoanManifest::Port.new(
      name: "archive", source: :declared, required_type: CardTypes::REVIEW, mode: :child
    )
    assert child_port.accepts?(CardTypes::BOTH)
  end

  test "planner delivers A to L.probe and B to L.scan at minimum fee" do
    result = scenario(permit_a_probe: true).solve

    assert result.found?
    by_item = result.assignments.to_h { |assignment| [assignment.item.id, assignment] }

    assert_equal "/Volumes/CARD/shared/L.probe", by_item[:A].candidate.path
    assert_equal "/Volumes/CARD/shared/L.scan", by_item[:B].candidate.path
    assert_equal 20, result.total_cost

    assert_equal [CardTypes::REVIEW, CardTypes::SCAN],
      [by_item[:A].receipt.declared_call_type, by_item[:A].receipt.name_only_call_type]
    assert_equal [CardTypes::REVIEW, CardTypes::SCAN],
      [by_item[:B].receipt.declared_call_type, by_item[:B].receipt.name_only_call_type]

    path_keys = result.assignments.map { |assignment| assignment.candidate.path_key }
    assert_equal path_keys.uniq.size, path_keys.size
  end

  test "treats case-variant occupied paths as already taken" do
    planner = Marcel::LoanManifest::Planner.build do |builder|
      builder.item :A, display_name: "A", io: attachment, declared_type: CardTypes::REVIEW
      builder.occupy "/Volumes/CARD/SHARED/L.SCAN"
      builder.allow :A, "/Volumes/CARD/shared/l.scan", cost: 10
      builder.port "archive", source: :declared, requires: CardTypes::REVIEW
      builder.port "loan", source: :name_only, requires: CardTypes::SCAN
    end

    result = planner.solve
    refute result.found?
    assert_equal ["/Volumes/CARD/shared/l.scan"], result.occupied_passable_paths[:A]
  end

  test "minimizes fees and breaks ties in candidate registration order" do
    planner = Marcel::LoanManifest::Planner.build do |builder|
      builder.item :A, display_name: "A", io: attachment, declared_type: CardTypes::REVIEW
      builder.allow :A, "/volume/pricey.scan", cost: 10
      builder.allow :A, "/volume/cheap.scan", cost: 3
      builder.port "archive", source: :declared, requires: CardTypes::REVIEW
      builder.port "loan", source: :name_only, requires: CardTypes::SCAN
    end

    result = planner.solve
    assert result.found?
    assert_equal "/volume/cheap.scan", result.assignments.first.candidate.path
    assert_equal 3, result.total_cost

    tied = Marcel::LoanManifest::Planner.build do |builder|
      builder.item :A, display_name: "A", io: attachment, declared_type: CardTypes::REVIEW
      builder.allow :A, "/volume/first.scan", cost: 5
      builder.allow :A, "/volume/second.scan", cost: 5
      builder.port "archive", source: :declared, requires: CardTypes::REVIEW
      builder.port "loan", source: :name_only, requires: CardTypes::SCAN
    end

    assert_equal "/volume/first.scan", tied.solve.assignments.first.candidate.path
  end

  test "optimizes the whole list rather than each item greedily" do
    # A greedy pick for A (the shared 5-fee path) would force B onto the 100-fee
    # path for 105 total; giving A its 6-fee path leaves the shared one for B at 11.
    planner = Marcel::LoanManifest::Planner.build do |builder|
      builder.item :A, display_name: "A", io: attachment, declared_type: CardTypes::REVIEW
      builder.item :B, display_name: "B", io: attachment, declared_type: CardTypes::REVIEW

      builder.allow :A, "/volume/shared.scan", cost: 5
      builder.allow :A, "/volume/a-only.scan", cost: 6
      builder.allow :B, "/volume/shared.scan", cost: 5
      builder.allow :B, "/volume/b-only.scan", cost: 100

      builder.port "archive", source: :declared, requires: CardTypes::REVIEW
      builder.port "loan", source: :name_only, requires: CardTypes::SCAN
    end

    result = planner.solve
    assert result.found?
    by_item = result.assignments.to_h { |assignment| [assignment.item.id, assignment.candidate.path] }
    assert_equal "/volume/a-only.scan", by_item[:A]
    assert_equal "/volume/shared.scan", by_item[:B]
    assert_equal 11, result.total_cost
  end

  test "breaks equal-fee lists by original then candidate registration order" do
    planner = Marcel::LoanManifest::Planner.build do |builder|
      builder.item :A, display_name: "A", io: attachment, declared_type: CardTypes::REVIEW
      builder.item :B, display_name: "B", io: attachment, declared_type: CardTypes::REVIEW

      builder.allow :A, "/volume/a-first.scan", cost: 5
      builder.allow :A, "/volume/a-second.scan", cost: 5
      builder.allow :B, "/volume/b-first.scan", cost: 5
      builder.allow :B, "/volume/b-second.scan", cost: 5

      builder.port "archive", source: :declared, requires: CardTypes::REVIEW
      builder.port "loan", source: :name_only, requires: CardTypes::SCAN
    end

    paths = planner.solve.assignments.map { |assignment| assignment.candidate.path }
    assert_equal ["/volume/a-first.scan", "/volume/b-first.scan"], paths
  end

  test "cannot use empty both paths once A loses L.probe and explains why" do
    result = scenario(permit_a_probe: false).solve

    refute result.found?

    result.diagnostics.each do |item_id, detail|
      rejection = detail[:rejected].find { |entry| entry[:path].end_with?(".both") }
      assert rejection, "expected #{item_id} to have its .both candidate rejected"
      assert_equal CardTypes::BOTH, rejection[:receipt].declared_call_type
      failure = rejection[:port_failures].find { |entry| entry[:port] == "archive (review sign-off)" }
      assert_equal CardTypes::REVIEW, failure[:required_type]
      assert_equal CardTypes::BOTH, failure[:actual_type]
    end

    assert_equal ["/Volumes/CARD/incoming/held.probe"], result.occupied_passable_paths[:A]
    assert_nil result.occupied_passable_paths[:B]
  end

  test "an un-declared fixture reads identically at both ports and cannot earn review" do
    rows = [
      ["plain-card", CardTypes::CARD],
      ["plain.scan", CardTypes::SCAN],
      ["plain.both", CardTypes::BOTH],
    ]

    rows.each do |name, expected|
      assert_equal expected, detect(attachment, name)
    end

    planner = Marcel::LoanManifest::Planner.build do |builder|
      builder.item :C, display_name: "un-declared", io: attachment
      builder.allow :C, "/volume/c.scan", cost: 10
      builder.allow :C, "/volume/c.both", cost: 3
      builder.port "archive (review sign-off)", source: :declared, requires: CardTypes::REVIEW
      builder.port "loan (scan sign-off)", source: :name_only, requires: CardTypes::SCAN
    end

    result = planner.solve
    refute result.found?
    assert_equal [:C], result.unlabellable_items
  end

  private

  def scenario(permit_a_probe:)
    Marcel::LoanManifest::Planner.build do |builder|
      builder.item :A, display_name: "original A", io: attachment, declared_type: CardTypes::REVIEW
      builder.item :B, display_name: "original B", io: attachment, declared_type: CardTypes::REVIEW

      builder.occupy "/Volumes/CARD/incoming/HELD.PROBE"

      builder.allow :A, "/Volumes/CARD/shared/L.scan", cost: 10
      builder.allow :A, "/Volumes/CARD/shared/L.probe", cost: 10 if permit_a_probe
      builder.allow :A, "/Volumes/CARD/incoming/held.probe", cost: 8
      builder.allow :A, "/Volumes/CARD/A/A.both", cost: 3

      builder.allow :B, "/Volumes/CARD/shared/L.scan", cost: 10
      builder.allow :B, "/Volumes/CARD/B/B.both", cost: 3

      builder.port "archive (review sign-off)", source: :declared,
        requires: CardTypes::REVIEW, mode: :exact
      builder.port "loan (scan sign-off)", source: :name_only,
        requires: CardTypes::SCAN, mode: :exact
    end
  end
end
