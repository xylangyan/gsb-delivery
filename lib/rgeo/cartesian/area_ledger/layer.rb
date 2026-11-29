# frozen_string_literal: true

module RGeo
  module Cartesian
    class AreaLedger
      # One arrival of geometry for a layer. A delivery is either closed
      # (it contributes polygon area) or open (only linework). Open deliveries
      # are never used to complete a polygon: a line that only has endpoints
      # remains unresolved rather than being closed by assumption.
      class Delivery # :nodoc:
        ROLES = %i[land water].freeze

        attr_reader :id, :revision_id, :geometry, :sequence, :regions, :closed_flag, :role

        def initialize(id:, revision_id:, geometry:, closed:, sequence:, regions:, tolerance:, role: :land)
          @id = id.to_s
          @revision_id = revision_id.to_s
          @geometry = geometry
          @closed_flag = closed
          @sequence = sequence
          @regions = normalize_regions(regions)
          @tolerance = tolerance
          @role = normalize_role(role)
        end

        def effective_closed?
          !closed_polygons.empty?
        end

        # True when the delivery claims to be authoritative for area, even if
        # it is an explicitly empty polygon. This distinguishes "nothing has
        # arrived yet" from "the new revision says there is no land here".
        def declares_closed?
          return false if @closed_flag == false
          return true if @closed_flag == true

          GeometryUtil.polygon?(@geometry)
        end

        # Polygon parts delivered by this arrival. A delivery explicitly marked
        # open never contributes polygons, even if its geometry happens to be a
        # polygon.
        def closed_polygons
          @closed_polygons ||= begin
            if @closed_flag == false
              []
            else
              parts = GeometryUtil.polygon_components(@geometry, @tolerance)
              parts.concat(closed_line_rings)
              parts
            end
          end
        end

        def land?
          @role == :land
        end

        def water?
          @role == :water
        end

        # Open line segments carried by this delivery. Segments that coincide
        # with a closed boundary are resolved in Revision.
        def open_segments
          @open_segments ||= begin
            segments = []
            if @closed_flag == false
              segments.concat(GeometryUtil.line_segments(@geometry, @tolerance))
            else
              GeometryUtil.each_line(@geometry) do |line|
                points = GeometryUtil.line_points(line, @tolerance)
                next if points.size >= 4 && GeometryUtil.same_point?(points.first, points.last, @tolerance)

                points.each_cons(2) do |a, b|
                  segments << [a, b] unless GeometryUtil.same_point?(a, b, @tolerance)
                end
              end
            end
            segments
          end
        end

        def boundary_segments
          closed_polygons.flat_map do |shell, holes|
            [shell, *holes].flat_map { |ring| ring.each_cons(2).to_a }
          end
        end

        def region_polygons(region_id)
          geometry = @regions[region_id.to_s]
          return [] unless geometry

          GeometryUtil.polygon_components(geometry, @tolerance)
        end

        private

        def normalize_role(role)
          normalized = (role || :land).to_sym
          ROLES.include?(normalized) ? normalized : :land
        end

        def normalize_regions(regions)
          return {} unless regions

          regions.each_with_object({}) do |(key, value), result|
            result[key.to_s] = value
          end
        end

        # A line string/delivery that is explicitly closed and forms a ring can
        # act as a polygon. This is intentionally stricter than "first point
        # equals last point": the caller must mark it closed.
        def closed_line_rings
          return [] unless @closed_flag == true

          result = []
          GeometryUtil.each_line(@geometry) do |line|
            points = GeometryUtil.line_points(line, @tolerance)
            next unless points.size >= 4
            next unless GeometryUtil.same_point?(points.first, points.last, @tolerance)
            next if GeometryUtil.signed_area(points).abs <= @tolerance

            result << [points, []]
          end
          result
        end
      end

      # A revision of a layer, made of an optional baseline plus ordered
      # deliveries. The baseline is already agreed and present in every prefix.
      class Revision # :nodoc:
        attr_reader :id, :deliveries, :region_geometries, :base_geometry, :partition_geometries

        def initialize(id:, tolerance:)
          @id = id.to_s
          @tolerance = tolerance
          @deliveries = []
          @region_geometries = {}
          @partition_geometries = {}
          @base_geometry = nil
        end

        def add(geometry:, closed:, regions:, delivery_id: nil, role: :land)
          delivery = Delivery.new(
            id: delivery_id || "delivery-#{@deliveries.size + 1}",
            revision_id: @id,
            geometry: geometry,
            closed: closed,
            sequence: @deliveries.size + 1,
            regions: regions,
            tolerance: @tolerance,
            role: role
          )
          @deliveries << delivery
          add_regions(regions)
          delivery
        end

        def base_geometry=(geometry)
          @base_geometry = geometry
        end

        def add_regions(regions)
          return if regions.nil?

          regions.each { |key, value| @region_geometries[key.to_s] = value }
        end

        def add_partitions(partitions)
          return if partitions.nil?

          partitions.each { |key, value| @partition_geometries[key.to_s] = value }
        end

        def known?
          @deliveries.any?(&:declares_closed?)
        end

        def prefix(count)
          copy = Revision.new(id: "#{@id}@#{count}", tolerance: @tolerance)
          copy.base_geometry = @base_geometry
          @deliveries.first(count).each { |delivery| copy.deliveries << delivery }
          copy.add_regions(@region_geometries)
          copy.add_partitions(@partition_geometries)
          copy
        end

        # Closed rings paired with the delivery sequence that produced them.
        # Sequence 0 is the agreed baseline. These pairs are used to keep batch
        # views from showing edges that have not arrived yet.
        def ring_sources(upto: nil)
          result = []
          if @base_geometry
            GeometryUtil.each_polygon(@base_geometry) do |polygon|
              result << [GeometryUtil.line_points(polygon.exterior_ring, @tolerance), 0]
              polygon.interior_rings.each do |ring|
                result << [GeometryUtil.line_points(ring, @tolerance), 0]
              end
            end
          end
          selected_deliveries(upto).each do |delivery|
            delivery.closed_polygons.each do |shell, holes|
              result << [shell, delivery.sequence]
              holes.each { |hole| result << [hole, delivery.sequence] }
            end
          end
          result
        end

        # Land polygons available at this revision/prefix. The baseline is
        # always included; deliveries are included up to +upto+. Water
        # deliveries are excluded from the land area.
        def closed_polygons(upto: nil)
          base = @base_geometry ? GeometryUtil.polygon_components(@base_geometry, @tolerance) : []
          base + selected_deliveries(upto).select(&:land?).flat_map(&:closed_polygons)
        end

        # True when the prefix has at least one delivery that authoritatively
        # declares closed land/water, even if that declaration is empty.
        def declares_closed?(upto: nil)
          selected_deliveries(upto).any?(&:declares_closed?)
        end

        # Water polygons (explicit exclusions) available at this prefix.
        def water_polygons(upto: nil)
          selected_deliveries(upto).select(&:water?).flat_map(&:closed_polygons)
        end

        # All closed rings with their stored orientation. Used by coastline
        # classification, where clockwise/anticlockwise is meaningful.
        def oriented_rings(upto: nil)
          rings = []
          if @base_geometry
            GeometryUtil.each_polygon(@base_geometry) do |polygon|
              rings << GeometryUtil.line_points(polygon.exterior_ring, @tolerance)
              polygon.interior_rings.each do |ring|
                rings << GeometryUtil.line_points(ring, @tolerance)
              end
            end
          end
          selected_deliveries(upto).select(&:land?).each do |delivery|
            delivery.closed_polygons.each do |shell, holes|
              rings << shell
              rings.concat(holes)
            end
          end
          rings
        end

        def boundary_segments(upto: nil)
          base = if @base_geometry
                   GeometryUtil.polygon_components(@base_geometry, @tolerance).flat_map do |shell, holes|
                     [shell, *holes].flat_map { |ring| ring.each_cons(2).to_a }
                   end
                 else
                   []
                 end
          base + selected_deliveries(upto).flat_map(&:boundary_segments)
        end

        # Open linework still not resolved. A closed delivery supersedes all
        # earlier open deliveries: once the actual closed edge arrives, the
        # earlier endpoint-only fragment is no longer pending. Open deliveries
        # that arrive *after* the last closed delivery are still unresolved.
        def unresolved_open_segments(upto: nil)
          selected = selected_deliveries(upto)
          last_closed = selected.rindex(&:effective_closed?)
          pending = last_closed ? selected[(last_closed + 1)..] : selected
          pending.flat_map(&:open_segments)
        end

        def selected_deliveries(upto)
          return @deliveries if upto.nil?

          @deliveries.first(upto)
        end
      end

      # A named layer. Each layer gets its own arrangements; geometries from
      # different layers are never snapped to one another.
      class Layer # :nodoc:
        KINDS = %i[polygon coastline].freeze

        attr_reader :id, :revisions, :default_regions, :default_partitions, :kind

        def initialize(id:, tolerance:, kind: :polygon)
          @id = id.to_s
          @tolerance = tolerance
          @kind = normalize_kind(kind)
          @revisions = {}
          @default_regions = {}
          @default_partitions = {}
        end

        def revision(revision_id)
          key = revision_id.to_s
          @revisions[key] ||= Revision.new(id: key, tolerance: @tolerance)
        end

        def add(revision_id, geometry:, closed: nil, regions: nil, delivery_id: nil, base: false,
                role: :land, partitions: nil)
          revision = revision(revision_id)
          revision.add_partitions(partitions)
          if base
            revision.base_geometry = geometry
            revision.add_regions(regions)
            return nil
          end

          revision.add(
            geometry: geometry,
            closed: closed,
            regions: regions,
            delivery_id: delivery_id,
            role: role
          )
        end

        def add_regions(revision_id, regions)
          revision(revision_id).add_regions(regions)
        end

        def add_partitions(revision_id, partitions)
          revision(revision_id).add_partitions(partitions)
        end

        def default_regions=(regions)
          @default_regions = normalize_geometry_map(regions)
        end

        def default_partitions=(partitions)
          @default_partitions = normalize_geometry_map(partitions)
        end

        def regions_for(revision_id)
          revision = @revisions[revision_id.to_s]
          local = revision ? revision.region_geometries : {}
          local.empty? ? @default_regions : local
        end

        def partitions_for(revision_id)
          revision = @revisions[revision_id.to_s]
          local = revision ? revision.partition_geometries : {}
          local.empty? ? @default_partitions : local
        end

        private

        def normalize_kind(kind)
          normalized = (kind || :polygon).to_sym
          KINDS.include?(normalized) ? normalized : :polygon
        end

        def normalize_geometry_map(map)
          (map || {}).each_with_object({}) { |(key, value), result| result[key.to_s] = value }
        end
      end
    end
  end
end
