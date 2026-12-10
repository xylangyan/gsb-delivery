# frozen_string_literal: true

module ConfigStation
  # A sign-off (签单): one approved correction applied to every site.
  #
  # It lists, item by item, the authorized locations and the content
  # each location may be corrected to, and it carries the release
  # version (发布版号) each site publishes once it confirms.
  class SignOff
    # One correctable entry: every listed location receives the same
    # approved content and must keep reading it from one shared
    # source.
    class Item
      attr_reader :locations, :content

      def initialize(locations:, content:)
        raise ArgumentError, "an item must list at least one location" if locations.empty?
        unless PlainData.plain?(content)
          raise ArgumentError, "correctable content must be plain scalars, lists or mappings"
        end

        @locations = locations.map { |loc| loc.map(&:to_s).freeze }.freeze
        @content = content
      end
    end

    attr_reader :version, :releases, :items

    def initialize(version:, releases:, items:)
      @version = version
      @releases = releases.transform_keys(&:to_s).freeze
      @items = items.map { |item| item.is_a?(Item) ? item : Item.new(**item) }.freeze
    end

    # The release version a site publishes when it confirms this
    # correction.  Raises KeyError when the sign-off carries no
    # release for the site.
    def release_for(site_id)
      @releases.fetch(site_id.to_s)
    end

    # Every authorized location, each listed once.
    def authorized_locations
      @items.flat_map(&:locations).uniq
    end

    def authorized?(path)
      authorized_locations.include?(path.map(&:to_s))
    end
  end
end
