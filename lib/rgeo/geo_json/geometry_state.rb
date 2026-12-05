# frozen_string_literal: true

module RGeo
  module GeoJSON
    # The three states a GeoJSON Feature can use to describe the absence of a
    # geometry. They are deliberately distinct:
    #
    # [<tt>:absent</tt>]
    #   The Feature has no +geometry+ member at all. The record is still
    #   waiting for a supplement and may be filled later.
    # [<tt>:null</tt>]
    #   The Feature has <tt>"geometry": null</tt>. This confirms that the
    #   original occurrence has no outline.
    # [<tt>:empty</tt>]
    #   The Feature has an empty GeometryCollection. This confirms that the
    #   original occurrence was examined and found to be empty.
    # [<tt>:present</tt>]
    #   The Feature has a non-empty geometry.
    #
    # A missing member and an explicit null both decode to a nil
    # <tt>Feature#geometry</tt>. Only the presence metadata distinguishes
    # them, and only coders created with one of the presence options populate
    # it. Legacy decoding leaves the state at <tt>:null</tt> for a nil
    # geometry and never synthesizes a state from another feature with the
    # same id.
    module GeometryState
      ABSENT = :absent
      NULL = :null
      EMPTY = :empty
      PRESENT = :present

      ALL = [ABSENT, NULL, EMPTY, PRESENT].freeze
      FILLABLE = ABSENT
      CONFIRMED_WITHOUT_GEOMETRY = [NULL, EMPTY].freeze

      class << self
        # Returns the state of a decoded geometry. +key_present+ records
        # whether the +geometry+ member was present in the source object.
        def for_decoded(geometry, key_present:)
          return ABSENT unless key_present
          return NULL if geometry.nil?
          return EMPTY if empty_collection?(geometry)

          PRESENT
        end

        # Best-effort state for a geometry that was built programmatically.
        # A programmatically constructed nil geometry is treated as an
        # explicit null, which is the historical encoding behavior.
        def for_geometry(geometry)
          return NULL if geometry.nil?
          return EMPTY if empty_collection?(geometry)

          PRESENT
        end

        def empty_collection?(geometry)
          return false unless RGeo::Feature::GeometryCollection === geometry
          return true if geometry.respond_to?(:num_geometries) && geometry.num_geometries == 0
          return true if geometry.respond_to?(:empty?) && geometry.empty?

          geometry.respond_to?(:elements) && geometry.elements.empty?
        end

        def valid?(state)
          ALL.include?(state)
        end

        def fillable?(state)
          state == ABSENT
        end

        def confirmed_without_geometry?(state)
          CONFIRMED_WITHOUT_GEOMETRY.include?(state)
        end
      end
    end
  end
end
