module Geocoder

  ##
  # Attribute delivery records to service zones based on geocoding
  # results from one or more lookup services.
  #
  # Each result is treated as evidence. Rooftop-precise coordinates and
  # real bounding boxes (eg Google's +bounds+) are provable; a viewport
  # is display-only and is never used as proof of location. Zones are
  # simple bounding boxes and may cross the antimeridian (180°/-180°).
  #
  module ZoneAttribution

    # small tolerance for floating point boundary comparisons
    EPSILON = 1e-9

    ##
    # A named service zone defined by a bounding box:
    # [south, west, north, east]. If west > east the box crosses
    # the antimeridian (eg west = 179.0, east = -179.0).
    #
    class Zone
      attr_reader :name, :box

      def initialize(name, box)
        @name = name
        @box = box.map(&:to_f)
      end

      def south; box[0]; end
      def west;  box[1]; end
      def north; box[2]; end
      def east;  box[3]; end

      def crosses_antimeridian?
        west > east
      end

      def contains_point?(latitude, longitude)
        contains_box?([latitude, longitude, latitude, longitude])
      end

      ##
      # True if the given box ([south, west, north, east]) lies
      # entirely within this zone.
      #
      def contains_box?(other)
        return false if other.nil?
        os, ow, on, oe = other.map(&:to_f)
        lat_contained =
          south - EPSILON <= os && os <= on && on <= north + EPSILON
        lat_contained && longitude_interval_contained?(ow, oe)
      end

      ##
      # True if the given box shares any area with this zone.
      #
      def intersects_box?(other)
        return false if other.nil?
        os, ow, on, oe = other.map(&:to_f)
        lat_overlap = os <= north + EPSILON && on >= south - EPSILON
        lat_overlap && longitude_intervals_intersect?(ow, oe)
      end

      def to_s
        name.to_s
      end

      private

      def longitude_interval_contained?(other_west, other_east)
        ZoneAttribution.longitude_offset(other_west, west) +
          ZoneAttribution.longitude_span(other_west, other_east) <=
          ZoneAttribution.longitude_span(west, east) + EPSILON
      end

      def longitude_intervals_intersect?(other_west, other_east)
        ZoneAttribution.longitude_offset(other_west, west) <=
          ZoneAttribution.longitude_span(west, east) + EPSILON ||
        ZoneAttribution.longitude_offset(west, other_west) <=
          ZoneAttribution.longitude_span(other_west, other_east) + EPSILON
      end
    end

    ##
    # One geocoding result seen as evidence about a record's location.
    # Reports which kind of evidence the lookup service provided:
    #
    #   :bounds      real bounding box (provable interval)
    #   :coordinates rooftop-precise point (provable)
    #   :viewport    display-only map viewport (not provable)
    #   :none        nothing usable
    #
    class Evidence
      ROOFTOP_PRECISIONS = %w[
        rooftop exact house premise subpremise point pointaddress parcel
      ]
      STREET_PRECISIONS = %w[
        range_interpolated geometric_center street route intersection near range
      ]

      attr_reader :result, :source

      def initialize(result, source = nil)
        @result = result
        @source = source || default_source
      end

      def precision
        safely(:precision)
      end

      def precision_level
        p = precision.to_s.downcase
        return :rooftop if ROOFTOP_PRECISIONS.include?(p)
        return :street  if STREET_PRECISIONS.include?(p)
        return :unknown if p.empty?
        :other
      end

      ##
      # True if the service claims rooftop-level precision.
      #
      def precise?
        precision_level == :rooftop
      end

      def coordinates
        safely(:coordinates)
      end

      ##
      # Real bounding box of the feature, if the service provides one.
      #
      def bounds
        safely(:bounds)
      end

      ##
      # Display-only map viewport. Never used as proof of location.
      #
      def viewport
        safely(:viewport)
      end

      def kind
        return :bounds if bounds
        return :coordinates if precise? && valid_coordinates?
        return :viewport if viewport
        :none
      end

      ##
      # The interval that can actually be proven from this result:
      # the real bounds if given, otherwise the point itself when
      # precision is rooftop-level. Nil when only a display viewport
      # (or nothing) is available.
      #
      def provable_box
        case kind
        when :bounds
          bounds
        when :coordinates
          lat, lng = coordinates
          [lat, lng, lat, lng]
        end
      end

      def provable?
        !provable_box.nil?
      end

      private

      def default_source
        result.class.name.split('::').last.downcase.to_sym
      end

      def valid_coordinates?
        coordinates.is_a?(Array) && coordinates.size == 2 &&
          coordinates.all? { |c| c.is_a?(Numeric) }
      end

      def safely(method)
        result.respond_to?(method) ? result.send(method) : nil
      rescue StandardError
        nil
      end
    end

    ##
    # The judgement for a single record. Status is one of:
    #
    #   :attributed  assigned to exactly one zone
    #   :pending     not enough provable evidence yet
    #   :conflict    provable evidence points to different zones
    #
    # Pending reasons: :missing_boundary (no provable interval),
    # :spanning_zones (real boundary crosses zone borders),
    # :outside_zones (provable, but in no known zone).
    #
    class Determination
      STATUSES = [:attributed, :pending, :conflict]
      REASONS = [nil, :missing_boundary, :spanning_zones, :outside_zones,
        :zones_disagree]

      attr_reader :record, :zone, :status, :reason, :evidence

      def initialize(record, zone, status, reason, evidence)
        unless STATUSES.include?(status)
          raise ArgumentError, "invalid status: #{status.inspect}"
        end
        unless REASONS.include?(reason)
          raise ArgumentError, "invalid reason: #{reason.inspect}"
        end
        @record = record
        @zone = zone
        @status = status
        @reason = reason
        @evidence = evidence
      end

      def attributed?
        status == :attributed
      end

      def pending?
        status == :pending
      end

      def conflict?
        status == :conflict
      end

      def zone_name
        zone && zone.name
      end
    end

    ##
    # Batch result: determinations grouped by status, each one
    # traceable back to its original record.
    #
    class Report
      include Enumerable

      attr_reader :determinations

      def initialize(determinations)
        @determinations = determinations
      end

      def each(&block)
        determinations.each(&block)
      end

      def attributed
        determinations.select(&:attributed?)
      end

      def pending
        determinations.select(&:pending?)
      end

      def conflicts
        determinations.select(&:conflict?)
      end

      def missing_boundary
        pending.select { |d| d.reason == :missing_boundary }
      end

      ##
      # Find the determination for a given original record.
      #
      def for_record(record)
        determinations.find { |d| d.record == record }
      end
    end

    ##
    # Judge a single record. +results+ is an array of Geocoder results
    # (or Evidence objects), +zones+ an array of Zone objects.
    # Returns a Determination.
    #
    def self.determine(record, results, zones)
      evidence = results.map { |r| r.is_a?(Evidence) ? r : Evidence.new(r) }
      provable = evidence.select(&:provable?)

      if provable.empty?
        return Determination.new(record, nil, :pending, :missing_boundary, evidence)
      end

      matched_zones = []
      spanning = false
      provable.each do |ev|
        containing = zones.select { |z| z.contains_box?(ev.provable_box) }
        if containing.size == 1
          matched_zones << containing.first
        elsif containing.size > 1
          spanning = true
        elsif zones.count { |z| z.intersects_box?(ev.provable_box) } > 1
          spanning = true
        end
      end

      matched_zones.uniq!
      if matched_zones.size > 1
        Determination.new(record, nil, :conflict, :zones_disagree, evidence)
      elsif matched_zones.size == 1
        Determination.new(record, matched_zones.first, :attributed, nil, evidence)
      else
        Determination.new(record, nil, :pending,
          spanning ? :spanning_zones : :outside_zones, evidence)
      end
    end

    ##
    # Judge a batch of records. +records+ is a hash of
    # record => [results] or an array of [record, results] pairs.
    # Returns a Report.
    #
    def self.attribute(records, zones)
      pairs = records.is_a?(Hash) ? records.to_a : records
      Report.new(pairs.map { |record, results| determine(record, results, zones) })
    end

    ##
    # Longitude distance in degrees travelling east from +west+ to
    # +east+ across the antimeridian if necessary. A point has span 0.
    #
    def self.longitude_span(west, east)
      (east.to_f - west.to_f) % 360.0
    end

    ##
    # Position of +longitude+ travelling east from +from+.
    #
    def self.longitude_offset(longitude, from)
      (longitude.to_f - from.to_f) % 360.0
    end
  end
end
