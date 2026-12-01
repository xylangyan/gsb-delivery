# frozen_string_literal: true

module RGeo
  module GeoJSON
    # Offline coverage calculation for geographic coordinates.
    #
    # Longitudes are treated as positions on a circle instead of as values on
    # a number line. The resulting coverage is therefore the shortest arc that
    # contains every non-empty geometry, split into one or two ordinary
    # longitude intervals whose west bound is not greater than their east
    # bound. The original coordinates and any declared GeoJSON bbox are left
    # untouched.
    class Bounds
      # A single input feature or geometry and the coordinates it contributes.
      class Record
        attr_reader :feature
        attr_reader :geometry
        attr_reader :coordinates

        def initialize(feature, geometry, coordinates)
          @feature = feature
          @geometry = geometry
          @coordinates = coordinates.freeze
        end

        def id
          return unless @feature
          if @feature.respond_to?(:feature_id)
            @feature.feature_id
          elsif @feature.respond_to?(:id)
            @feature.id
          end
        end

        alias feature_id id

        def empty?
          @geometry.nil? || @coordinates.empty? || (@geometry.respond_to?(:empty?) && @geometry.empty?)
        end

        def identity
          @feature || @geometry
        end
      end

      DEFAULT_TOLERANCE = 1e-9

      attr_reader :anchor
      attr_reader :south
      attr_reader :north
      attr_reader :records
      attr_reader :tie_break

      alias min_latitude south
      alias max_latitude north

      # Build coverage for a GeoJSON hash/string/IO, an RGeo geometry, a
      # GeoJSON::Feature, or a GeoJSON::FeatureCollection.
      #
      # Options:
      #
      # [<tt>:anchor</tt>]
      #   Longitude used to choose between equally short covering arcs.
      # [<tt>:anchor_longitude</tt>]
      #   Alias for <tt>:anchor</tt>.
      # [<tt>:geo_factory</tt>]
      #   Factory used when the input is still encoded GeoJSON.
      # [<tt>:tolerance</tt>]
      #   Floating point tolerance used for ties and bbox comparison.
      def initialize(object, opts = {})
        opts = { anchor: opts } if opts.is_a?(Numeric)
        opts ||= {}
        @tolerance = opts.fetch(:tolerance, DEFAULT_TOLERANCE).to_f
        anchor = opts[:anchor]
        anchor = opts[:anchor_longitude] if anchor.nil?
        anchor = opts[:longitude_anchor] if anchor.nil?
        @anchor = anchor.nil? ? nil : normalize_longitude(anchor)
        input = prepare_input(object)
        @declared_bbox = extract_declared_bbox(input)
        @records = []
        @longitudes = []
        @latitudes = []
        @point_count = 0

        decoded = decode(input, opts)
        @declared_bbox ||= extract_declared_bbox(decoded)
        collect(decoded)

        @unique_longitudes = @longitudes.map { |value| normalize_longitude(value) }.uniq.sort
        @south = @latitudes.min
        @north = @latitudes.max
        @point_count = 0 if @unique_longitudes.empty?
        build_candidates
        choose_candidate
        freeze_result
      end

      def self.compute(object, opts = {})
        new(object, opts)
      end

      def self.for(object, opts = {})
        new(object, opts)
      end

      # Returns the chosen longitude intervals as [west, east] pairs. There is
      # at most one interval when the coverage does not cross the antimeridian,
      # and two intervals when it does.
      attr_reader :intervals
      alias longitude_intervals intervals
      alias segments intervals
      alias ranges intervals
      alias longitude_ranges intervals

      # Returns the chosen intervals expanded to [west, south, east, north]
      # windows. Every window is non-wrapping, so it can be passed directly to
      # a conventional bbox query.
      def windows
        return [] if @intervals.empty?
        @intervals.map { |west, east| [west, @south, east, @north] }
      end
      alias bboxes windows
      alias query_windows windows

      # Returns a GeoJSON-style bbox for the chosen coverage. A coverage that
      # crosses the antimeridian is represented with west greater than east,
      # as specified by RFC 7946 section 5.2.
      def bbox
        return if @intervals.empty?
        [@intervals.first[0], @south, @intervals.last[1], @north]
      end
      alias computed_bbox bbox
      alias to_bbox bbox

      # Returns the one or two non-wrapping intervals in west-to-east order.
      def ordered_intervals
        @intervals.sort_by { |west, east| [west, east] }
      end
      alias sorted_intervals ordered_intervals

      # Returns true when the selected coverage needs two windows.
      def split?
        @intervals.size > 1
      end
      alias crosses_antimeridian? split?
      alias dateline? split?
      alias wraps? split?

      # Returns the bbox exactly as it was declared in the input, without
      # normalization or replacement. Returns nil when no bbox was declared.
      attr_reader :declared_bbox

      def declared_bbox?
        !@declared_bbox.nil?
      end

      # Splits the declared bbox into non-wrapping longitude intervals. The
      # original declaration remains available through #declared_bbox.
      def declared_bbox_intervals
        return unless declared_bbox_valid?
        west, _south, east, = declared_bbox_extent
        if west <= east
          [[west.to_f, east.to_f]]
        else
          [[west.to_f, 180.0], [-180.0, east.to_f]]
        end
      end
      alias declared_intervals declared_bbox_intervals

      # True when the declared bbox covers the same longitude intervals and
      # latitude range as the computed coverage. Nil when no bbox was declared.
      def bbox_matches?
        return if @declared_bbox.nil?
        return false unless declared_bbox_valid?
        return false if @intervals.empty?
        declared_south = declared_bbox_extent[1]
        declared_north = declared_bbox_extent[3]
        return false unless close?(@south, declared_south) && close?(@north, declared_north)
        intervals_match?(@intervals, declared_bbox_intervals)
      end
      alias declared_bbox_matches? bbox_matches?
      alias bbox_consistent? bbox_matches?

      # True when the declared bbox covers every non-empty input coordinate
      # within the tolerance. Unlike #bbox_matches?, this accepts a valid but
      # non-minimal declaration. Nil when no bbox was declared.
      def bbox_covers?
        return if @declared_bbox.nil?
        return false unless declared_bbox_valid?
        return false if @intervals.empty?
        declared_south = declared_bbox_extent[1]
        declared_north = declared_bbox_extent[3]
        return false unless @south >= declared_south - @tolerance
        return false unless @north <= declared_north + @tolerance
        declared_bbox_intervals.all? do |west, east|
          @longitudes.all? do |longitude|
            contains_longitude?(west, east, normalize_longitude(longitude), false)
          end
        end
      end
      alias declared_bbox_covers? bbox_covers?
      alias bbox_coverage_valid? bbox_covers?

      def bbox_comparison
        return if @declared_bbox.nil?

        {
          declared: @declared_bbox.dup,
          computed: bbox && bbox.dup,
          computed_intervals: @intervals.map(&:dup),
          declared_intervals: declared_bbox_intervals && declared_bbox_intervals.map(&:dup),
          matches: bbox_matches?,
          covers: bbox_covers?,
          tolerance: @tolerance,
        }
      end
      alias bbox_check bbox_comparison
      alias bbox_verification bbox_comparison
      alias declared_bbox_result bbox_comparison

      # True when more than one equally short covering arc exists. The chosen
      # arc is recorded separately, so ambiguity is not hidden by the choice.
      def ambiguous?
        @ambiguous
      end
      alias tied? ambiguous?
      alias tie? ambiguous?

      def anchor_used?
        @ambiguous && !@anchor.nil?
      end
      alias resolved_by_anchor? anchor_used?

      # Returns all equally short candidate interval sets. When the minimum
      # covering arc is unique this contains one entry.
      def candidates
        @candidate_intervals.map(&:dup)
      end
      alias candidate_intervals candidates

      def selected_candidate
        @intervals.map(&:dup)
      end

      # Returns the chosen covering arc as [start, length] in degrees.
      def covering_arc
        return if @candidate_arcs.empty?
        [@selected_arc_start, @selected_arc_length]
      end
      alias minimum_covering_arc covering_arc
      alias arc covering_arc

      def longitude_span
        return 0.0 if @intervals.empty?
        @selected_arc_length
      end
      alias arc_length longitude_span
      alias span longitude_span

      def full_circle?
        !@intervals.empty? && close?(@selected_arc_length, 360.0)
      end

      def empty?
        @point_count == 0
      end
      alias empty_coverage? empty?
      alias no_geometry? empty?
      alias no_coverage? empty?

      def covered?
        !empty?
      end
      alias valid? covered?

      def point_count
        @point_count
      end

      def record_count
        @records.size
      end
      alias feature_count record_count

      def features
        @records.map(&:feature).compact
      end

      def empty_records
        @records.select(&:empty?)
      end

      def empty_features
        empty_records.map(&:feature).compact
      end

      def identities
        @records.map(&:identity).compact
      end

      def feature_ids
        @records.map(&:id)
      end

      def to_h
        {
          intervals: @intervals.map(&:dup),
          ordered_intervals: ordered_intervals.map(&:dup),
          windows: windows,
          bbox: bbox && bbox.dup,
          covering_arc: covering_arc && covering_arc.dup,
          south: @south,
          north: @north,
          longitude_span: longitude_span,
          split: split?,
          anchor: @anchor,
          ambiguous: ambiguous?,
          tie_break: @tie_break,
          candidates: candidates,
          declared_bbox: @declared_bbox && @declared_bbox.dup,
          bbox_matches: bbox_matches?,
          empty: empty?,
          point_count: point_count,
        }
      end

      def as_geojson
        result = {
          "type" => "GeometryCollection",
          "geometries" => [],
        }
        result["bbox"] = bbox.dup if bbox
        result["intervals"] = @intervals.map(&:dup)
        result["windows"] = windows
        result["declaredBbox"] = @declared_bbox.dup if @declared_bbox
        result["bboxMatches"] = bbox_matches? unless @declared_bbox.nil?
        result["ambiguous"] = ambiguous?
        result["anchor"] = @anchor unless @anchor.nil?
        result["tieBreak"] = @tie_break.to_s unless @tie_break.nil?
        result
      end
      alias to_geojson_hash as_geojson

      def to_geojson
        MultiJson.dump(as_geojson)
      end
      alias to_json to_geojson

      private

      def prepare_input(object)
        return object unless object.is_a?(String) || object.is_a?(IO)

        input = object.is_a?(IO) ? object.read : object
        MultiJson.load(input)
      rescue StandardError
        object
      end

      def decode(object, opts)
        return object unless object.is_a?(String) || object.is_a?(IO) || object.is_a?(Hash)

        coder = Coder.new(
          geo_factory: opts[:geo_factory] || RGeo::Cartesian.preferred_factory,
          entity_factory: opts[:entity_factory] || EntityFactory.instance
        )
        coder.decode(object)
      end

      def collect(object)
        case object
        when Feature
          add_feature(object)
        when FeatureCollection
          object.each { |feature| add_feature(feature) }
        when RGeo::Feature::Geometry
          add_geometry(object)
        when Hash
          decoded = decode(object, {})
          decoded.equal?(object) ? nil : collect(decoded)
        when nil
          nil
        else
          if object.respond_to?(:geometry) && object.respond_to?(:feature_id)
            add_feature(object)
          elsif object.is_a?(Enumerable)
            object.each { |item| collect(item) }
          end
        end
      end

      def add_feature(feature)
        geometry = feature.respond_to?(:geometry) ? feature.geometry : nil
        add_geometry(geometry, feature)
      end

      def add_geometry(geometry, feature = nil)
        coordinates = geometry.nil? ? [] : geometry_coordinates(geometry)
        @records << Record.new(feature, geometry, coordinates)
        coordinates.each do |longitude, latitude|
          @longitudes << longitude
          @latitudes << latitude
        end
        @point_count += coordinates.size
      end

      def geometry_coordinates(geometry)
        return [] if geometry.respond_to?(:empty?) && geometry.empty?

        coordinates = []
        case geometry
        when RGeo::Feature::Point
          coordinates << [geometry.x, geometry.y]
        when RGeo::Feature::LineString
          geometry.points.each { |point| coordinates << [point.x, point.y] }
        when RGeo::Feature::Polygon
          geometry_coordinates(geometry.exterior_ring).each { |coordinate| coordinates << coordinate }
          geometry.interior_rings.each do |ring|
            geometry_coordinates(ring).each { |coordinate| coordinates << coordinate }
          end
        when RGeo::Feature::MultiPoint
          geometry.each { |point| coordinates << [point.x, point.y] }
        when RGeo::Feature::MultiLineString
          geometry.each { |line| geometry_coordinates(line).each { |coordinate| coordinates << coordinate } }
        when RGeo::Feature::MultiPolygon
          geometry.each { |polygon| geometry_coordinates(polygon).each { |coordinate| coordinates << coordinate } }
        when RGeo::Feature::GeometryCollection
          geometry.each { |item| geometry_coordinates(item).each { |coordinate| coordinates << coordinate } }
        end
        coordinates
      end

      def extract_declared_bbox(object)
        bbox =
          if object.is_a?(Hash)
            object["bbox"] || object[:bbox]
          elsif object.respond_to?(:bbox)
            object.bbox
          end
        bbox.is_a?(Array) ? bbox.dup : nil
      end

      def declared_bbox_valid?
        @declared_bbox.is_a?(Array) && (@declared_bbox.size == 4 || @declared_bbox.size == 6) &&
          @declared_bbox.all? { |value| value.is_a?(Numeric) }
      end

      def declared_bbox_extent
        return unless declared_bbox_valid?
        if @declared_bbox.size == 4
          @declared_bbox.map(&:to_f)
        else
          [@declared_bbox[0], @declared_bbox[1], @declared_bbox[3], @declared_bbox[4]].map(&:to_f)
        end
      end

      def build_candidates
        if @unique_longitudes.empty?
          @candidate_arcs = []
        elsif @unique_longitudes.size == 1
          @candidate_arcs = [{ start: @unique_longitudes.first, length: 0.0 }]
        else
          @candidate_arcs = covering_arc_candidates(@unique_longitudes)
        end
        @candidate_intervals = @candidate_arcs.map { |arc| split_arc(arc[:start], arc[:length]) }
        @ambiguous = @candidate_arcs.size > 1
      end

      def covering_arc_candidates(longitudes)
        gaps = []
        longitudes.each_with_index do |longitude, index|
          following = index == longitudes.size - 1 ? longitudes.first + 360.0 : longitudes[index + 1]
          gaps << [following - longitude, index]
        end
        largest_gap = gaps.map(&:first).max
        largest_indexes = gaps.select { |gap, _index| close?(gap, largest_gap) }.map(&:last)

        largest_indexes.map do |index|
          start = index == longitudes.size - 1 ? longitudes.first : longitudes[index + 1]
          normalize_arc(start, 360.0 - gaps[index][0])
        end.sort_by { |arc| [arc[:start], arc[:length]] }
      end

      def normalize_arc(start, length)
        normalized_start = normalize_start(start)
        normalized_length = length.to_f
        if normalized_length > 360.0
          normalized_length = 360.0
        end
        { start: normalized_start, length: normalized_length }
      end

      def choose_candidate
        if @candidate_arcs.empty?
          @selected_arc_length = 0.0
          @selected_arc_start = nil
          @tie_break = nil
          return
        end

        selected_arc =
          if @ambiguous && !@anchor.nil?
            choose_by_anchor
          else
            @candidate_arcs.first
          end

        @selected_arc_length = selected_arc[:length]
        @selected_arc_start = selected_arc[:start]
        @intervals = split_arc(selected_arc[:start], selected_arc[:length])
        @tie_break =
          if !@ambiguous
            nil
          elsif @anchor.nil?
            :first
          else
            :anchor
          end
      end

      def choose_by_anchor
        @candidate_arcs.min_by do |arc|
          intervals = split_arc(arc[:start], arc[:length])
          containment =
            if intervals.any? { |west, east| contains_longitude?(west, east, @anchor, true) }
              0
            elsif intervals.any? { |west, east| contains_longitude?(west, east, @anchor, false) }
              1
            else
              2
            end
          distance =
            if containment == 1
              circular_distance(arc[:start], @anchor)
            else
              midpoint_distance(arc[:start], arc[:length], @anchor)
            end
          [containment, distance, arc[:start], arc[:length]]
        end
      end

      def midpoint_distance(start, length, longitude)
        midpoint = start + length / 2.0
        circular_distance(midpoint, longitude)
      end

      def circular_distance(one, other)
        difference = (one - other).abs % 360.0
        difference > 180.0 ? 360.0 - difference : difference
      end

      def normalize_longitude(value)
        longitude = value.to_f % 360.0
        longitude -= 360.0 if longitude > 180.0
        longitude = -180.0 if longitude == 180.0
        longitude
      end

      def normalize_start(value)
        normalize_longitude(value)
      end

      def split_arc(start, length)
        if close?(length, 360.0)
          return [[-180.0, 180.0]]
        end
        if close?(length, 0.0)
          longitude = normalize_longitude(start)
          return [[longitude, longitude]]
        end

        start = normalize_start(start)
        start = -180.0 if start == 180.0
        east = start + length

        if east <= 180.0 + @tolerance
          west = start
          east = [east, 180.0].min
          west = 180.0 if east == 180.0 && close?(west, -180.0)
          [[west, east]]
        else
          [[start, 180.0], [-180.0, east - 360.0]]
        end
      end

      def contains_longitude?(west, east, longitude, strict)
        if close?(west, east)
          return close?(longitude, west)
        end
        if strict
          longitude > west + @tolerance && longitude < east - @tolerance
        else
          longitude >= west - @tolerance && longitude <= east + @tolerance
        end
      end

      def intervals_match?(one, other)
        return false unless one.size == other.size

        remaining = other.map { |interval| interval.dup }
        one.each do |west, east|
          index = remaining.index do |other_west, other_east|
            close?(west, other_west) && close?(east, other_east)
          end
          return false unless index
          remaining.delete_at(index)
        end
        true
      end

      def close?(one, other)
        (one.to_f - other.to_f).abs <= @tolerance
      end

      def same_longitude?(one, other)
        return true if close?(one, other)
        difference = (one.to_f - other.to_f).abs % 360.0
        difference <= @tolerance || close?(difference, 360.0)
      end

      def freeze_result
        @intervals ||= []
        @south = nil if @point_count == 0
        @north = nil if @point_count == 0
        @records.freeze
        @longitudes.freeze
        @latitudes.freeze
        @unique_longitudes.freeze
        @candidate_arcs.freeze
        @candidate_intervals.each(&:freeze)
        @candidate_intervals.freeze
        @intervals.each(&:freeze)
        @intervals.freeze
        freeze
      end
    end

    LongitudeBounds = Bounds
    AntimeridianBounds = Bounds
    BoundsResult = Bounds
  end
end
