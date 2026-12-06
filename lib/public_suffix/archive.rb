# frozen_string_literal: true

require "date"

# = Public Suffix
#
# Domain name parser based on the Public Suffix List.
#
# Copyright (c) 2009-2026 Simone Carletti <weppos@weppos.net>

require_relative "archive/version"
require_relative "archive/observation"
require_relative "archive/ledger"
require_relative "archive/solver"
require_relative "archive/report"

module PublicSuffix
  module Archive

    # Audits a batch against a frozen set of approved rule versions.
    #
    # @example
    #   report = PublicSuffix::Archive.audit(
    #     versions: [
    #       { id: "2025-06", public_rules: ["com"],
    #         private_rules: ["*.svc.example.com", "!root.svc.example.com"],
    #         effective_from: "2025-01-01", effective_to: "2025-06-30" },
    #       { id: "2025-07", public_rules: ["com"],
    #         private_rules: ["*.svc.example.com"],
    #         effective_from: "2025-07-01" },
    #     ],
    #     observations: [
    #       { id: "A-1", host: "cdn.a.svc.example.com", count: 2,
    #         from: "2025-06-01", to: "2025-07-31" },
    #     ],
    #     receipts: [{ id: "R-1", kind: :same_date, members: ["A-1", "B-1"] }]
    #   )
    #
    #   report.platform_counts # => {"example.com" => {range: 2..2, ...}}
    #
    # @param versions [Array<Hash, Version>] approved frozen rule tables
    # @param catalog [Hash{String => Hash}] alternative version catalogue
    # @param observations [Array<Hash, Observation>] saved counts
    # @param batches [Hash{String => Hash}] batch-level observations
    # @param receipts [Array<Hash, Receipt>] cross-table receipts
    # @param date_proofs [Hash, Array] original occurrence-date proofs
    # @return [Report]
    def self.audit(versions: nil, catalog: nil, observations: nil, batches: nil,
                   receipts: [], date_proofs: {}, limit: nil)
      Ledger.new(
        versions: versions, catalog: catalog, observations: observations,
        batches: batches, receipts: receipts, date_proofs: date_proofs, limit: limit
      ).report
    end

    # Parses hosts under one frozen rule set, without enumerating solutions.
    #
    # @return [RuleSet]
    def self.rule_set(public_rules: [], private_rules: [])
      RuleSet.new(public_rules: public_rules, private_rules: private_rules)
    end

  end
end
