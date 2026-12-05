# frozen_string_literal: true

module RGeo
  module GeoJSON
    # This object encapsulates encoding and decoding settings (principally
    # the RGeo::Feature::Factory and the RGeo::GeoJSON::EntityFactory to
    # be used) so that you can encode and decode without specifying those
    # settings every time.
    class Coder
      # Create a new coder settings object. The geo factory is passed as
      # a required argument.
      #
      # Options include:
      #
      # [<tt>:geo_factory</tt>]
      #   Specifies the geo factory to use to create geometry objects.
      #   Defaults to the preferred cartesian factory.
      # [<tt>:entity_factory</tt>]
      #   Specifies an entity factory, which lets you override the types
      #   of GeoJSON entities that are created. It defaults to the default
      #   RGeo::GeoJSON::EntityFactory, which generates objects of type
      #   RGeo::GeoJSON::Feature or RGeo::GeoJSON::FeatureCollection.
      #   See RGeo::GeoJSON::EntityFactory for more information.
      # [<tt>:geometry_state</tt>]
      #   When true, decoded features carry the presence metadata described
      #   by RGeo::GeoJSON::GeometryState, distinguishing a missing
      #   +geometry+ member from an explicit null and from an empty
      #   GeometryCollection. This is opt-in; without it a nil geometry is
      #   always reported as <tt>:null</tt>.
      # [<tt>:occurrences</tt>]
      #   When true, decoded features carry a 1-based occurrence number
      #   among the features that share their ID in the same input.
      def initialize(opts = {})
        @geo_factory = opts[:geo_factory] || RGeo::Cartesian.preferred_factory
        @entity_factory = opts[:entity_factory] || EntityFactory.instance
        @track_geometry_state = opts[:geometry_state] ? true : false
        @track_occurrences = opts[:occurrences] ? true : false
        @num_coordinates = 2
        @num_coordinates += 1 if @geo_factory.property(:has_z_coordinate)
        @num_coordinates += 1 if @geo_factory.property(:has_m_coordinate)
      end

      # Encode the given object as GeoJSON. The object may be one of the
      # geometry objects specified in RGeo::Feature, or an appropriate
      # GeoJSON wrapper entity supported by this coder's entity factory.
      #
      # This method returns a JSON object (i.e. a hash). In order to
      # generate a string suitable for transmitting to a service, you
      # will need to JSON-encode it. This is usually accomplished by
      # calling <tt>to_json</tt> on the hash object, if you have the
      # appropriate JSON library installed.
      #
      # Returns nil if nil is passed in as the object.
      def encode(object)
        if @entity_factory.is_feature_collection?(object)
          {
            "type" => "FeatureCollection",
            "features" => @entity_factory.map_feature_collection(object) { |f| encode_feature(f) },
          }
        elsif @entity_factory.is_feature?(object)
          encode_feature(object)
        elsif object.nil?
          nil
        else
          encode_geometry(object)
        end
      end

      # Decode an object from GeoJSON. The input may be a JSON hash, a
      # String, or an IO object from which to read the JSON string.
      # If an error occurs, nil is returned.
      def decode(input)
        if input.is_a?(IO)
          input = input.read rescue nil
        end
        if input.is_a?(String)
          input = MultiJson.load(input)
        end
        return unless input.is_a?(Hash)

        case input["type"]
        when "FeatureCollection"
          features = input["features"]
          features = [] unless features.is_a?(Array)
          decoded_features = []
          occurrences = {}
          features.each do |f|
            if f["type"] == "Feature"
              occurrence = nil
              if @track_occurrences
                key = f["id"]
                occurrences[key] = occurrences.fetch(key, 0) + 1
                occurrence = occurrences[key]
              end
              decoded_features << decode_feature(f, occurrence)
            end
          end
          @entity_factory.feature_collection(decoded_features)
        when "Feature"
          decode_feature(input, @track_occurrences ? 1 : nil)
        else
          decode_geometry(input)
        end
      end

      # Returns the RGeo::Feature::Factory used to generate geometry objects.

      attr_reader :geo_factory

      # Returns the RGeo::GeoJSON::EntityFactory used to generate GeoJSON
      # wrapper entities.

      attr_reader :entity_factory

      private

      def encode_feature(object)
        geometry = @entity_factory.get_feature_geometry(object)
        geometry_state = geometry_state_for(object, geometry)
        json = { "type" => "Feature" }
        json["geometry"] = encode_geometry(geometry) unless geometry_state == GeometryState::ABSENT
        json["properties"] = @entity_factory.get_feature_properties(object).dup
        id = @entity_factory.get_feature_id(object)
        json["id"] = id if id
        json
      end

      def geometry_state_for(object, geometry)
        if object.respond_to?(:geometry_state) && GeometryState.valid?(object.geometry_state)
          object.geometry_state
        else
          GeometryState.for_geometry(geometry)
        end
      end

      def encode_geometry(object)
        case object
        when RGeo::Feature::Point
          {
            "type" => "Point",
            "coordinates" => object.coordinates
          }
        when RGeo::Feature::LineString
          {
            "type" => "LineString",
            "coordinates" => object.coordinates
          }
        when RGeo::Feature::Polygon
          {
            "type" => "Polygon",
            "coordinates" => object.coordinates
          }
        when RGeo::Feature::MultiPoint
          {
            "type" => "MultiPoint",
            "coordinates" => object.coordinates
          }
        when RGeo::Feature::MultiLineString
          {
            "type" => "MultiLineString",
            "coordinates" => object.coordinates
          }
        when RGeo::Feature::MultiPolygon
          {
            "type" => "MultiPolygon",
            "coordinates" => object.coordinates
          }
        when RGeo::Feature::GeometryCollection
          {
            "type" => "GeometryCollection",
            "geometries" => object.map { |geom| encode_geometry(geom) }
          }
        else
          nil
        end
      end

      def decode_feature(input, occurrence = nil)
        geometry = input["geometry"]
        key_present = input.key?("geometry")
        if geometry
          geometry = decode_geometry(geometry)
          return unless geometry
        end
        unless @track_geometry_state || @track_occurrences
          return @entity_factory.feature(geometry, input["id"], input["properties"])
        end

        geometry_state = GeometryState.for_decoded(geometry, key_present: key_present) if @track_geometry_state
        build_feature(geometry, input["id"], input["properties"],
                      geometry_state: geometry_state, occurrence: occurrence)
      end

      # Older entity factories implement #feature with three positional
      # arguments only. They keep working, but cannot receive the optional
      # presence metadata; their features are read through the legacy
      # single-nil interpretation.
      def build_feature(geometry, id, properties, geometry_state:, occurrence:)
        method = @entity_factory.method(:feature)
        accepts_keywords = method.parameters.any? do |type, _name|
          type == :key || type == :keyreq || type == :keyrest
        end
        if accepts_keywords
          @entity_factory.feature(geometry, id, properties,
                                  geometry_state: geometry_state, occurrence: occurrence)
        else
          @entity_factory.feature(geometry, id, properties)
        end
      end

      def decode_geometry(input)
        case input["type"]
        when "GeometryCollection"
          decode_geometry_collection(input)
        when "Point"
          decode_point_coords(input["coordinates"])
        when "LineString"
          decode_line_string_coords(input["coordinates"])
        when "Polygon"
          decode_polygon_coords(input["coordinates"])
        when "MultiPoint"
          decode_multi_point_coords(input["coordinates"])
        when "MultiLineString"
          decode_multi_line_string_coords(input["coordinates"])
        when "MultiPolygon"
          decode_multi_polygon_coords(input["coordinates"])
        else
          nil
        end
      end

      def decode_geometry_collection(input)
        geometries = input["geometries"]
        geometries = [] unless geometries.is_a?(Array)
        decoded_geometries = []
        geometries.each do |geometry|
          geometry = decode_geometry(geometry)
          decoded_geometries << geometry if geometry
        end
        @geo_factory.collection(decoded_geometries)
      end

      def decode_point_coords(point_coords)
        return unless point_coords.is_a?(Array)
        @geo_factory.point(*point_coords[0...@num_coordinates].map(&:to_f)) rescue nil
      end

      def decode_line_string_coords(line_coords)
        return unless line_coords.is_a?(Array)
        points = []
        line_coords.each do |point_coords|
          point = decode_point_coords(point_coords)
          points << point if point
        end
        @geo_factory.line_string(points)
      end

      def decode_polygon_coords(poly_coords)
        return unless poly_coords.is_a?(Array)
        rings = []
        poly_coords.each do |ring_coords|
          return unless ring_coords.is_a?(Array)
          points = []
          ring_coords.each do |point_coords|
            point = decode_point_coords(point_coords)
            points << point if point
          end
          ring = @geo_factory.linear_ring(points)
          rings << ring if ring
        end
        if rings.size == 0
          nil
        else
          @geo_factory.polygon(rings[0], rings[1..-1])
        end
      end

      def decode_multi_point_coords(multi_point_coords)
        return unless multi_point_coords.is_a?(Array)
        points = []
        multi_point_coords.each do |point_coords|
          point = decode_point_coords(point_coords)
          points << point if point
        end
        @geo_factory.multi_point(points)
      end

      def decode_multi_line_string_coords(multi_line_coords)
        return unless multi_line_coords.is_a?(Array)
        lines = []
        multi_line_coords.each do |line_coords|
          line = decode_line_string_coords(line_coords)
          lines << line if line
        end
        @geo_factory.multi_line_string(lines)
      end

      def decode_multi_polygon_coords(multi_polygon_coords)
        return unless multi_polygon_coords.is_a?(Array)
        polygons = []
        multi_polygon_coords.each do |poly_coords|
          poly = decode_polygon_coords(poly_coords)
          polygons << poly if poly
        end
        @geo_factory.multi_polygon(polygons)
      end
    end
  end
end
