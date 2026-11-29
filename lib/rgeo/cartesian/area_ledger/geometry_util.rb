# frozen_string_literal: true

module RGeo
  module Cartesian
    class AreaLedger
      # Coordinate-level helpers used by the ledger. Everything here works on
      # plain [x, y] arrays so that computations do not depend on the factory
      # that created the input geometries.
      module GeometryUtil # :nodoc:
        module_function

        def snap(value, tolerance)
          return 0.0 if value.abs < tolerance

          (value / tolerance).round * tolerance
        end

        def point(point, tolerance)
          [snap(point.x.to_f, tolerance), snap(point.y.to_f, tolerance)]
        end

        def point_key(point, tolerance)
          [snap(point[0].to_f, tolerance), snap(point[1].to_f, tolerance)]
        end

        def line_points(line, tolerance)
          line.points.map { |point| self.point(point, tolerance) }
        end

        def signed_area(ring)
          sum = 0.0
          ring.each_with_index do |point, index|
            nxt = ring[(index + 1) % ring.size]
            sum += (point[0] * nxt[1]) - (nxt[0] * point[1])
          end
          sum / 2.0
        end

        def ring_area(ring)
          signed_area(ring).abs
        end

        # Returns a closed ring with the requested winding. Counterclockwise
        # rings have positive signed area.
        def normalize_ring(ring, counter_clockwise: true, tolerance: 1e-9)
          result = ring.dup
          result.pop if result.size > 1 && same_point?(result.first, result.last, tolerance)
          return [] if result.empty?

          wanted = counter_clockwise ? 1 : -1
          result.reverse! if (signed_area(result) <=> 0) != wanted
          result << result.first
          result
        end

        def same_point?(a, b, tolerance)
          (a[0] - b[0]).abs <= tolerance && (a[1] - b[1]).abs <= tolerance
        end

        def point_on_segment?(point, a, b, tolerance)
          cross = ((b[0] - a[0]) * (point[1] - a[1])) - ((b[1] - a[1]) * (point[0] - a[0]))
          return false if cross.abs > tolerance * [1.0, segment_length(a, b)].max

          point[0] >= [a[0], b[0]].min - tolerance &&
            point[0] <= [a[0], b[0]].max + tolerance &&
            point[1] >= [a[1], b[1]].min - tolerance &&
            point[1] <= [a[1], b[1]].max + tolerance
        end

        def segment_length(a, b)
          Math.sqrt(((b[0] - a[0])**2) + ((b[1] - a[1])**2))
        end

        def distance(a, b)
          segment_length(a, b)
        end

        def segment_covered_by?(segment, edges, tolerance)
          a, b = segment
          edges.any? do |c, d|
            point_on_segment?(a, c, d, tolerance) && point_on_segment?(b, c, d, tolerance)
          end
        end

        def each_polygon(geometry, &block)
          case geometry
          when Feature::Polygon
            block.call(geometry)
          when Feature::MultiPolygon, Feature::GeometryCollection
            geometry.geometries.each { |child| each_polygon(child, &block) }
          end
        end

        def polygon?(geometry)
          Feature::Polygon === geometry || Feature::MultiPolygon === geometry
        end

        def linework?(geometry)
          return false if polygon?(geometry)

          Feature::LineString === geometry ||
            Feature::MultiLineString === geometry ||
            Feature::GeometryCollection === geometry
        end

        def each_line(geometry, &block)
          case geometry
          when Feature::LineString
            block.call(geometry)
          when Feature::MultiLineString, Feature::GeometryCollection
            geometry.geometries.each { |child| each_line(child, &block) }
          end
        end

        def line_segments(geometry, tolerance)
          segments = []
          each_line(geometry) do |line|
            line_points(line, tolerance).each_cons(2) do |a, b|
              segments << [a, b] unless same_point?(a, b, tolerance)
            end
          end
          segments
        end

        # Returns [[shell, holes], ...] for a polygon/multipolygon.
        def polygon_components(geometry, tolerance)
          components = []
          each_polygon(geometry) do |polygon|
            shell = line_points(polygon.exterior_ring, tolerance)
            holes = polygon.interior_rings.map { |ring| line_points(ring, tolerance) }
            components << [shell, holes]
          end
          components
        end

        def point_in_ring?(point, ring, tolerance)
          return false if ring.size < 3

          x = point[0]
          y = point[1]
          inside = false
          ring.each_with_index do |a, index|
            b = ring[(index + 1) % ring.size]
            return true if point_on_segment?(point, a, b, tolerance)

            next unless (a[1] > y) != (b[1] > y)

            x_intersection = ((b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])) + a[0]
            inside = !inside if x < x_intersection
          end
          inside
        end

        # Strict point-in-ring. Returns nil when the point lies on the ring.
        def strict_point_in_ring?(point, ring, tolerance)
          return false if ring.size < 3

          x = point[0]
          y = point[1]
          inside = false
          ring.each_with_index do |a, index|
            b = ring[(index + 1) % ring.size]
            return nil if point_on_segment?(point, a, b, tolerance)

            next unless (a[1] > y) != (b[1] > y)

            x_intersection = ((b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])) + a[0]
            inside = !inside if x < x_intersection
          end
          inside
        end

        def point_in_polygon?(point, shell, holes, tolerance)
          return false unless point_in_ring?(point, shell, tolerance)

          holes.none? { |hole| point_in_ring?(point, hole, tolerance) }
        end

        # A point strictly inside the polygon described by shell/holes. Chosen
        # on a horizontal scanline between consecutive vertex y values, which
        # avoids all vertices and edges.
        def representative_point(shell, holes, tolerance)
          y_values = ([shell] + holes).flat_map { |ring| ring.map { |point| point[1] } }.uniq.sort
          candidate_ys = []
          y_values.each_cons(2) do |low, high|
            candidate_ys << ((low + high) / 2.0) if high - low > tolerance
          end
          candidate_ys << ((y_values.min + y_values.max) / 2.0) if candidate_ys.empty?

          candidate_ys.each do |y|
            x_values = []
            ([shell] + holes).each do |ring|
              ring.each_with_index do |a, index|
                b = ring[(index + 1) % ring.size]
                next unless (a[1] > y) != (b[1] > y)

                x_values << (((b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])) + a[0])
              end
            end
            x_values = x_values.sort.uniq
            x_values.each_cons(2) do |low, high|
              next unless high - low > tolerance

              candidate = [(low + high) / 2.0, y]
              return candidate if point_in_polygon?(candidate, shell, holes, tolerance)
            end
          end

          [
            shell.sum { |point| point[0] } / shell.size,
            shell.sum { |point| point[1] } / shell.size
          ]
        end

        def format_number(value)
          value = 0.0 if value.abs < 1e-12
          value.to_s
        end
      end
    end
  end
end
