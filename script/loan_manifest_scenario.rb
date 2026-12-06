# frozen_string_literal: true

# End-to-end delivery-list scenario for the reshoot attachments. Run with:
#
#   ruby -Ilib script/loan_manifest_scenario.rb
#
# It registers the archive-local card taxonomy, builds the limited local
# attachments purely in memory, and drives both real Marcel detection ports
# through the loan manifest planner. Every expected outcome is asserted.

require "stringio"
require_relative "../lib/marcel/loan_manifest"

module LoanManifestScenario
  CardTypes = Marcel::LoanManifest::CardTypes

  module Helpers
    def attachment
      StringIO.new(Marcel::LoanManifest::CardTypes::MAGIC.dup)
    end

    def planner(permit_a_probe:)
      Marcel::LoanManifest::Planner.build do |builder|
        # Two distinct originals. The archive's old operation declared "review";
        # the loan port is never told that.
        builder.item :A, display_name: "original A", io: attachment,
          declared_type: Marcel::LoanManifest::CardTypes::REVIEW
        builder.item :B, display_name: "original B", io: attachment,
          declared_type: Marcel::LoanManifest::CardTypes::REVIEW

        # A path already taken on the target volume, recorded in a different
        # case. The volume side treats paths as case-equivalent placeholders.
        builder.occupy "/Volumes/CARD/incoming/HELD.PROBE"

        # Candidate registration order is the tie-break order.
        builder.allow :A, "/Volumes/CARD/shared/L.scan", cost: 10
        builder.allow :A, "/Volumes/CARD/shared/L.probe", cost: 10 if permit_a_probe
        builder.allow :A, "/Volumes/CARD/incoming/held.probe", cost: 8
        builder.allow :A, "/Volumes/CARD/A/A.both", cost: 3

        builder.allow :B, "/Volumes/CARD/shared/L.scan", cost: 10
        builder.allow :B, "/Volumes/CARD/B/B.both", cost: 3

        # Archive port: filename, body sniffing and the old operation declaration.
        builder.port "archive (review sign-off)", source: :declared,
          requires: Marcel::LoanManifest::CardTypes::REVIEW, mode: :exact
        # Loan port: filename and body only; it does not trust the declaration.
        builder.port "loan (scan sign-off)", source: :name_only,
          requires: Marcel::LoanManifest::CardTypes::SCAN, mode: :exact
      end
    end

    def check(condition, message)
      raise "scenario failure: #{message}" unless condition
    end
  end

  class << self
    include Helpers

    def run
      Marcel::LoanManifest::CardTypes.register!

      full_permission
      probe_permission_revoked
      undeclared_fixture
      puts "All loan manifest scenarios passed."
    end

    def full_permission
      result = planner(permit_a_probe: true).solve
      check result.found?, "expected a complete delivery list"

      by_item = result.assignments.to_h { |assignment| [assignment.item.id, assignment] }
      check by_item[:A].candidate.path == "/Volumes/CARD/shared/L.probe",
        "expected A on L.probe, got #{by_item[:A].candidate.path}"
      check by_item[:B].candidate.path == "/Volumes/CARD/shared/L.scan",
        "expected B on L.scan, got #{by_item[:B].candidate.path}"
      check result.total_cost == 20, "expected total fee 20, got #{result.total_cost}"

      a_receipt = by_item[:A].receipt
      check a_receipt.declared_call_type == CardTypes::REVIEW && a_receipt.name_only_call_type == CardTypes::SCAN,
        "A receipt was #{a_receipt.inspect}"
      b_receipt = by_item[:B].receipt
      check b_receipt.declared_call_type == CardTypes::REVIEW && b_receipt.name_only_call_type == CardTypes::SCAN,
        "B receipt was #{b_receipt.inspect}"

      paths = result.assignments.map { |assignment| assignment.candidate.path_key }
      check paths.uniq.size == paths.size, "two items share one path"

      puts "== Scenario 1: minimum-fee complete delivery =="
      puts Marcel::LoanManifest::Report.render(result)
      puts
    end

    def probe_permission_revoked
      result = planner(permit_a_probe: false).solve
      check !result.found?, "expected no delivery list once A loses L.probe"

      result.diagnostics.each do |item_id, detail|
        both_rejection = detail[:rejected].find { |rejection| rejection[:path].end_with?(".both") }
        check both_rejection, "expected #{item_id}'s .both path to be rejected"
        failure = both_rejection[:port_failures].find { |entry| entry[:port].start_with?("archive") }
        check failure && failure[:actual_type] == CardTypes::BOTH && failure[:required_type] == CardTypes::REVIEW,
          "expected the archive port to read #{CardTypes::BOTH} and still require #{CardTypes::REVIEW}"

        available_passing = detail[:passing] - detail[:occupied_passing]
        check available_passing == ["/Volumes/CARD/shared/L.scan"],
          "expected only L.scan to be available for #{item_id}, got #{available_passing.inspect}"
      end

      check result.occupied_passable_paths[:A] == ["/Volumes/CARD/incoming/held.probe"],
        "expected held.probe to be reported as an occupied passable path for A"

      puts "== Scenario 2: L.probe revoked; empty .both paths cannot rescue delivery =="
      puts Marcel::LoanManifest::Report.render(result)
      puts
    end

    def undeclared_fixture
      io = attachment

      # The same un-declared local fixture through both ports. With no declared
      # type the two calls can only diverge via the filename extension.
      fallback_rows = [
        ["no extension", "plain-card"],
        ["scan extension", "plain.scan"],
        ["both extension", "plain.both"],
      ].map do |label, name|
        io.rewind
        archive_type = Marcel::MimeType.for(io, name: name)
        io.rewind
        loan_type = Marcel::MimeType.for(io, name: name)
        [label, archive_type, loan_type]
      end

      # With a declaration the ports diverge even on one fixture.
      io.rewind
      declared_review = Marcel::MimeType.for(io, name: "plain.scan", declared_type: CardTypes::REVIEW)
      io.rewind
      name_only = Marcel::MimeType.for(io, name: "plain.scan")

      check fallback_rows.map { |row| row.last(2) }.all? { |pair| pair.uniq.size == 1 },
        "un-declared fixture should read identically at both ports"
      check fallback_rows[0][1] == CardTypes::CARD, "bare fixture should fall back to #{CardTypes::CARD}"
      check fallback_rows[1][1] == CardTypes::SCAN, ".scan should read #{CardTypes::SCAN}"
      check fallback_rows[2][1] == CardTypes::BOTH, ".both should read #{CardTypes::BOTH}"
      check declared_review == CardTypes::REVIEW && name_only == CardTypes::SCAN,
        "declared review should split the ports into review/scan"

      # An un-declared original can never earn the review sign-off through the
      # permitted scan/both names, so its delivery is impossible.
      planner = Marcel::LoanManifest::Planner.build do |builder|
        builder.item :C, display_name: "un-declared fixture", io: attachment
        builder.allow :C, "/Volumes/CARD/C/C.scan", cost: 10
        builder.allow :C, "/Volumes/CARD/C/C.both", cost: 3
        builder.port "archive (review sign-off)", source: :declared, requires: CardTypes::REVIEW, mode: :exact
        builder.port "loan (scan sign-off)", source: :name_only, requires: CardTypes::SCAN, mode: :exact
      end
      result = planner.solve
      check !result.found?, "un-declared fixture must not pass a review port"
      check result.unlabellable_items == [:C],
        "expected C to be unlabellable, got #{result.unlabellable_items.inspect}"

      puts "== Scenario 3: un-declared local fixture, two-port fallback comparison =="
      fallback_rows.each { |label, archive_type, loan_type| puts "  #{label.ljust(16)} archive=#{archive_type}  loan=#{loan_type}" }
      puts "  declared review  archive=#{declared_review}  loan=#{name_only} (ports diverge)"
      puts Marcel::LoanManifest::Report.render(result)
    end
  end
end

LoanManifestScenario.run
