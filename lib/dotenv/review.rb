require "dotenv/review/scanner"
require "dotenv/review/index"
require "dotenv/review/report"
require "dotenv/review/comparison"
require "dotenv/review/board"
require "dotenv/review/preview"
require "dotenv/review/verify"

module Dotenv
  # Review tooling for `.env` texts.
  #
  # Reviews a text as it actually sits in the repository: every value is
  # traced back to the original bytes it came from (half-open byte ranges,
  # CRLF preserved), revisions are compared to tell business value changes
  # apart from mere source boundary corrections, and large texts are
  # re-reviewed incrementally so a small correction does not require
  # processing every independent block before affected results show up.
  #
  # Only plain assignments and variable references are resolved; command
  # substitution is out of scope.
  module Review
    # Scans +text+ and returns the raw syntactic events.
    def self.scan(text)
      Scanner.new(text).events
    end

    # Builds a resolved, queryable index of one revision.
    def self.index(text, env: {})
      Index.build(text, env: env)
    end

    # Builds a report grouping matches, bad lines, value content and
    # resolution failures for one revision.
    def self.report(text, env: {})
      Report.new(index(text, env: env))
    end

    # Compares two revisions given their texts or indexes.
    def self.compare(old, new)
      old = index(old) unless old.is_a?(Index)
      new = index(new) unless new.is_a?(Index)
      Comparison.new(old, new)
    end

    # Checks a text item-by-item against Dotenv's native parser.
    def self.verify(text, env: ENV)
      Verify.call(text, env: env)
    end
  end
end
