# frozen_string_literal: true

require_relative "domain"
require_relative "version"
require_relative "errors"
require_relative "rule"
require_relative "list"

require_relative "release/model"
require_relative "release/reader"
require_relative "release/solver"
require_relative "release/planner"
require_relative "release/book"
require_relative "release/reconciler"
require_relative "release/io"
require_relative "release/runner"
require_relative "release/demo"
require_relative "release/cli"

# PublicSuffix::Release implements the offline suffix-rulebook release workflow:
#
# * keep only approved source rules with per-rule issuance costs,
# * solve the jointly-consistent minimum-cost rule selection for both gateway
#   calibers (public ICANN only, and public plus private hosting rules),
# * render one reopenable PSL-format rulebook,
# * reopen it through the real {PublicSuffix::List} reading mouths and emit
#   receipts (suffix, registrable domain, registrability) for every host,
# * reconcile every receipt row with the business sign-off and localize the
#   stuck host plus its related source rules on failure.
module PublicSuffix
  module Release

    # Convenience entry point for the full plan -> book -> reconcile pipeline.
    #
    # @param rules [Array<Hash, RuleSpec>] approved source rules with costs
    # @param signoff [Array<Hash, SignOffRow>] signed-off host expectations
    # @param batch [Array<String>] optional pre-release batch hosts
    # @param out_dir [String, nil] when given, writes the finished artifacts
    # @return [Runner::Result]
    def self.run(rules:, signoff:, batch: nil, out_dir: nil, **options)
      Runner.call(rules: rules, signoff: signoff, batch: batch, out_dir: out_dir, **options)
    end

    def self.plan(rules:, signoff:, **options)
      Planner.new(rules: rules, signoff: signoff, **options).call
    end

    def self.receipts(book, hosts, caliber: :both)
      calibers = calibers_for(caliber)
      mouths =
        if book.is_a?(Rulebook)
          book.readers
        elsif File.file?(book)
          Classifier.both_from_file(book)
        else
          {
            PUBLIC  => Classifier.from_content(book, caliber: PUBLIC),
            PRIVATE => Classifier.from_content(book, caliber: PRIVATE)
          }
        end

      calibers.flat_map do |current|
        hosts.map { |host| mouths[current].classify(host) }
      end
    end

    def self.reconcile(book, signoff, selected_rules: nil)
      Reconciler.new(book: book, signoff_rows: signoff, selected_rules: selected_rules).run
    end

  end
end
