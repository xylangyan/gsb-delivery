# frozen_string_literal: true

module Marcel
  module LoanManifest
    # Archive-local card taxonomy for the reshoot workflow. It is registered at
    # runtime instead of being generated into tables.rb, so the shipped MIME
    # tables are untouched.
    module CardTypes
      # Both real detection ports sniff this short header, which only identifies
      # the base card type; declared type and filename extension then refine it.
      MAGIC = "CARD\n".b

      CARD = "application/x-card"
      REVIEW = "application/x-review"
      SCAN = "application/x-scan"
      BOTH = "application/x-both"

      class << self
        def register!
          return if @registered

          # Magic alone yields the base type. review and scan are disjoint
          # subclasses of card; both is the narrower joint subclass of both.
          Marcel::MimeType.extend CARD, magic: [[0, MAGIC]]
          Marcel::MimeType.extend REVIEW, extensions: %w(review), parents: CARD
          Marcel::MimeType.extend SCAN, extensions: %w(scan probe), parents: CARD
          Marcel::MimeType.extend BOTH, extensions: %w(both), parents: [REVIEW, SCAN]

          @registered = true
        end
      end
    end
  end
end
