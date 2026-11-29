# frozen_string_literal: true

require "json"

module RGeo
  module Cartesian
    # AreaLedger compares polygon layers between two revisions and produces an
    # auditable old-face to new-face area change table.
    #
    # Rules enforced by the ledger:
    #
    # * Layers never share an arrangement. A coastline revision in one layer
    #   cannot move or re-attribute a survey area in another layer, even when
    #   the two layers share a physical edge with the same coordinates.
    # * Each revision is classified independently. Closed polygon area is
    #   land; faces outside it are water. For +kind: :coastline+ layers, ring
    #   orientation is honored: counterclockwise rings are land and clockwise
    #   rings are water.
    # * Open linework (for example a refined coastline where only endpoints
    #   have arrived) makes the adjacent faces +unknown+ instead of guessing a
    #   closure. Unknown area is reported, never silently counted as gain or
    #   loss.
    # * Areas reconcile three ways: old polygon area, new polygon area, and
    #   the sum of per-edge allocated deltas.
    #
    # Example:
    #
    #   ledger = RGeo::Cartesian::AreaLedger.new
    #   ledger.add("A", "2019", old_a, regions: { "A" => old_a })
    #   ledger.add("A", "2024", new_a, regions: { "A" => new_a })
    #   ledger.add("coast", "2019", old_coast, kind: :coastline)
    #   ledger.add("coast", "2024", new_coast, kind: :coastline)
    #   report = ledger.compare(old: "2019", new: "2024")
    #   report.layer("A")[:classes] # => {retained:, gained:, lost:, ...}
    #
    class AreaLedger
      DEFAULT_TOLERANCE = 1e-9

      attr_reader :layers, :tolerance

      def initialize(tolerance: DEFAULT_TOLERANCE)
        @tolerance = tolerance
        @layers = {}
      end

      # Creates or returns a layer.
      #
      # +kind+ is +:polygon+ (default) or +:coastline+. A coastline layer
      # interprets the orientation of closed rings: counterclockwise is land,
      # clockwise is water. Polygon layers ignore ring orientation.
      #
      # +regions+ is an optional hash of stable parcel ids to geometry.
      # +partitions+ is an optional hash of stable tile/sheet ids to geometry.
      def layer(layer_id, regions: nil, partitions: nil, kind: :polygon)
        key = layer_id.to_s
        layer = (@layers[key] ||= Layer.new(id: key, tolerance: @tolerance, kind: kind))
        layer.default_regions = regions if regions
        layer.default_partitions = partitions if partitions
        layer
      end

      # Adds one delivery to a layer revision.
      #
      # +closed+ may be:
      # * +nil+  - infer: polygons are closed, linework is open
      # * +true+ - treat a closed LineString/LinearRing ring as a polygon
      # * +false+- always treat the geometry as open linework
      #
      # +regions+ optionally carries parcel geometries keyed by stable id.
      # +partitions+ optionally carries tile/sheet geometries.
      # +role+ is +:land+ (default) or +:water+ for explicit water polygons.
      # +base: true+ stores the geometry as the agreed baseline of the
      # revision; it is present in every prefix produced by #compare_batches.
      def add(layer_id, revision_id, geometry, closed: nil, regions: nil, partitions: nil,
              delivery_id: nil, base: false, role: :land, kind: nil)
        target = layer(layer_id, regions: regions, partitions: partitions)
        if kind && target.kind != kind.to_sym
          target = (@layers[layer_id.to_s] = Layer.new(
            id: layer_id, tolerance: @tolerance, kind: kind
          ))
          target.default_regions = regions if regions
          target.default_partitions = partitions if partitions
        end

        target.add(
          revision_id,
          geometry: geometry,
          closed: closed,
          regions: regions,
          partitions: partitions,
          delivery_id: delivery_id,
          base: base,
          role: role
        )
      end

      def add_geometry(layer_id, revision_id, geometry, **options)
        add(layer_id, revision_id, geometry, **options)
      end

      def revisions
        @layers.values.flat_map { |layer| layer.revisions.keys }.uniq
      end

      # Compares two revisions. Every registered layer participates. A layer
      # that has no geometry at +new_revision+ inherits its old revision (the
      # layer did not change).
      def compare(old:, new:, layers: nil)
        build_report(old: old, new: new, layers: layers)
      end

      # Compares an old revision against each prefix of the new revision's
      # deliveries, then the full new revision. The returned Report has the
      # full comparison in #layers and the prefixes in #batches.
      def compare_batches(old:, new:, layers: nil)
        selected = selected_layers(layers)
        max_deliveries = selected.map do |layer|
          revision = layer.revisions[new.to_s]
          revision ? revision.deliveries.size : 0
        end.max || 0

        batches = (1..max_deliveries).map do |count|
          build_report(old: old, new: new, layers: layers, batch: count)
        end
        build_report(old: old, new: new, layers: layers, batches: batches)
      end

      private

      def selected_layers(layers)
        return @layers.values if layers.nil?

        Array(layers).map do |layer_id|
          @layers[layer_id.to_s] ||
            raise(ArgumentError, "Unknown layer: #{layer_id.inspect}")
        end
      end

      def build_report(old:, new:, layers:, batch: nil, batches: [])
        selected = selected_layers(layers)
        raise ArgumentError, "No layers registered" if selected.empty?

        validate_revision!(old, selected)
        validate_revision!(new, selected)

        layer_results = selected.map do |layer|
          old_revision = revision_for(layer, old, fallback: layer.revisions[new.to_s])
          full_new_revision = revision_for(layer, new, fallback: old_revision)
          new_revision = batch ? full_new_revision.prefix(batch) : full_new_revision
          Comparison.new(
            layer: layer,
            old_revision: old_revision,
            new_revision: new_revision,
            full_new_revision: full_new_revision,
            tolerance: @tolerance,
            batch: batch
          ).result
        end

        Report.new(
          old: old.to_s,
          new: new.to_s,
          layers: layer_results,
          batches: batches,
          tolerance: @tolerance
        )
      end

      # A revision id must exist in at least one selected layer; otherwise a
      # typo would silently compare a layer with itself.
      def validate_revision!(revision_id, layers)
        return if layers.any? { |layer| layer.revisions.key?(revision_id.to_s) }

        known = layers.flat_map { |layer| layer.revisions.keys }.uniq
        raise ArgumentError,
              "Unknown revision #{revision_id.inspect}; known revisions: #{known.inspect}"
      end

      # A layer that has no geometry at a revision is unchanged at that
      # revision and uses its other revision on both sides.
      def revision_for(layer, revision_id, fallback: nil)
        layer.revisions[revision_id.to_s] || fallback
      end
    end
  end
end
