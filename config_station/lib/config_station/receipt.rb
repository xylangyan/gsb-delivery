# frozen_string_literal: true

module ConfigStation
  # A site's receipt (回执) for a correction: the effective value of
  # every cabinet, the sharing relations verified on the loaded
  # configuration, and the release version the site published.
  class Receipt
    attr_reader :site_id, :version, :release, :cabinet_values, :sharing

    def initialize(site_id:, version:, release:, cabinet_values:, sharing:, applied:)
      @site_id = site_id
      @version = version
      @release = release
      @cabinet_values = cabinet_values
      @sharing = sharing
      @applied = applied
    end

    # False when the correction was already covered by a newer
    # version at this site (crossed arrival) and nothing changed.
    def applied?
      @applied
    end
  end
end
