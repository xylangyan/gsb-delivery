# frozen_string_literal: true

module Feedjira
  # Marks feed parsers whose entries carry publisher Atom IDs.
  module AtomFeed
    def atom_feed?
      true
    end
  end
end
