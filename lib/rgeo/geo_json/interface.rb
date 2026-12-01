# frozen_string_literal: true

module RGeo
  module GeoJSON
    class << self
      # High-level convenience routine for encoding an object as GeoJSON.
      # Pass the object, which may one of the geometry objects specified
      # in RGeo::Feature, or an appropriate GeoJSON wrapper entity such
      # as RGeo::GeoJSON::Feature or RGeo::GeoJSON::FeatureCollection.
      #
      # The only option supported is <tt>:entity_factory</tt>, which lets
      # you override the types of GeoJSON entities supported. See
      # RGeo::GeoJSON::EntityFactory for more information. By default,
      # encode supports objects of type RGeo::GeoJSON::Feature and
      # RGeo::GeoJSON::FeatureCollection.
      def encode(object, opts = {})
        coder(opts).encode(object)
      end

      # High-level convenience routine for decoding an object from GeoJSON.
      # The input may be a JSON hash, a String, or an IO object from which
      # to read the JSON string.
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
      def decode(input, opts = {})
        coder(opts).decode(input)
      end

      # Creates and returns a coder object of type RGeo::GeoJSON::Coder
      # that encapsulates encoding and decoding settings (principally the
      # RGeo::Feature::Factory and the RGeo::GeoJSON::EntityFactory to be
      # used).
      #
      # The geo factory is a required argument. Other options include:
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
      def coder(opts = {})
        Coder.new(opts)
      end

      # Computes an antimeridian-aware longitude coverage for the given
      # GeoJSON input, geometry, feature, or feature collection.
      #
      # Unlike the minimum/maximum longitude in a plain bbox, the result
      # follows the shorter arc around the longitude circle. It is returned
      # as one or two ordinary [west, east] intervals that do not wrap, so a
      # conventional window query can consume it directly. A declared bbox
      # on the input is retained verbatim and verified separately.
      #
      # Options:
      #
      # [<tt>:anchor</tt>]
      #   Longitude used to choose when equally short covering arcs exist.
      # [<tt>:geo_factory</tt>]
      #   Factory used when decoding encoded GeoJSON.
      # [<tt>:tolerance</tt>]
      #   Tolerance used for tie and bbox comparisons.
      def bounds(object, opts = {})
        Bounds.new(object, opts)
      end
      alias compute_bounds bounds
      alias longitude_bounds bounds
      alias geographic_bounds bounds
      alias antimeridian_bounds bounds
      alias bounds_check bounds
      alias check_bounds bounds
      alias extent bounds
      alias bbox_for bounds
      # Returns only the selected longitude intervals. These are ordinary
      # [west, east] pairs and never wrap past the antimeridian.
      def longitude_intervals(object, opts = {})
        bounds(object, opts).intervals
      end
      alias intervals_for longitude_intervals
      alias ranges_for longitude_intervals

      # Returns the selected coverage as one or two non-wrapping
      # [west, south, east, north] windows.
      def query_windows(object, opts = {})
        bounds(object, opts).windows
      end
      alias windows_for query_windows
      alias bbox_windows query_windows

      # Compares a declared bbox, when present, with the computed coverage.
      # Returns nil when the input has no bbox declaration.
      def verify_bbox(object, opts = {})
        bounds(object, opts).bbox_comparison
      end
      alias bbox_check verify_bbox
    end
  end
end
