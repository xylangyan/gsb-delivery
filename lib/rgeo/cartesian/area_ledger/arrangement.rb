# frozen_string_literal: true

module RGeo
  module Cartesian
    class AreaLedger
      # Builds a planar arrangement from a collection of segments and returns
      # the bounded faces. Segments are split at every intersection (including
      # T junctions and collinear overlaps). Half-edges are then traversed in
      # both directions so that each bounded face is returned once, together
      # with the face lying on each side of every atomic edge.
      #
      # The arrangement deliberately carries no layer/revision knowledge.
      # Callers build one arrangement per layer so that boundaries belonging
      # to different layers can never be merged by coordinate.
      class Arrangement # :nodoc:
        Segment = Struct.new(:a, :b, :label, keyword_init: true)

        attr_reader :tolerance

        def initialize(tolerance: 1e-9)
          @tolerance = tolerance
          @segments = []
        end

        # Adds a segment. +label+ is an opaque value retained for provenance.
        def add_segment(a, b, label = nil)
          a = GeometryUtil.point_key(a, tolerance)
          b = GeometryUtil.point_key(b, tolerance)
          return if GeometryUtil.same_point?(a, b, tolerance)

          @segments << Segment.new(a: a, b: b, label: label)
        end

        def empty?
          @segments.empty?
        end

        # Returns the bounded faces of the arrangement. Each face is a hash:
        #   :id         - integer face id
        #   :ring       - outer boundary, counterclockwise and closed
        #   :holes      - inner boundaries, clockwise and closed
        #   :area       - positive area excluding holes
        #   :edges      - canonical undirected keys of all boundary edges
        #   :point      - a point strictly inside the face
        #   :directed   - directed boundary edges (outer ring and holes)
        def faces
          return @faces if defined?(@faces)

          build_cycles
          build_faces
        end

        # Canonical atomic edge keys and endpoints. Values contain :a, :b,
        # :labels, and :directed occurrences.
        def atomic_edges
          @atomic_edges ||= build_atomic_edges
        end

        # For a canonical edge key [a, b], returns { left:, right: } face ids.
        # +left+ is the face on the left of a -> b, +right+ the face on the
        # left of b -> a. Either may be nil for the unbounded face.
        def edge_faces
          faces
          @edge_faces
        end

        # All boundary cycles, before assigning holes to faces. Positive
        # cycles are counterclockwise, negative cycles are clockwise.
        def cycles
          return @cycles if defined?(@cycles)

          build_cycles
          @cycles
        end

        # Canonical keys of atomic edges that are not traversed as part of a
        # closed boundary. Dangling spurs are included even though the
        # half-edge walk steps over them.
        def dangling_edge_keys
          atomic_edges.keys.reject { |key| traversable_edges.key?(key) }
        end

        # Atomic edges with degree-one spurs removed. Only these can bound a
        # face.
        def traversable_edges
          @traversable_edges ||= prune_degree_one(atomic_edges.dup)
        end

        def vertices
          atomic_edges.each_with_object({}) do |(key, _data), result|
            result[key[0]] = true
            result[key[1]] = true
          end.keys
        end

        private

        def build_atomic_edges
          return @atomic_edges if defined?(@atomic_edges)
          split_points = @segments.map { |segment| [segment.a, segment.b] }

          @segments.each_with_index do |first, first_index|
            @segments.each_with_index do |second, second_index|
              next unless second_index > first_index

              intersections(first.a, first.b, second.a, second.b).each do |point|
                split_points[first_index] << point
                split_points[second_index] << point
              end
            end
          end

          result = {}
          @segments.each_with_index do |segment, index|
            points = split_points[index]
                   .select { |point| GeometryUtil.point_on_segment?(point, segment.a, segment.b, tolerance) }
                   .uniq { |point| GeometryUtil.point_key(point, tolerance) }
                   .sort_by { |point| GeometryUtil.distance(segment.a, point) }

            points.each_cons(2) do |a, b|
              next if GeometryUtil.same_point?(a, b, tolerance)

              key = canonical_key(a, b)
              data = (result[key] ||= {
                a: key[0],
                b: key[1],
                labels: [],
                directed: []
              })
              data[:labels] << segment.label unless segment.label.nil?
              data[:directed] << { from: a, to: b, label: segment.label }
            end
          end
          result.each_value { |data| data[:labels] = data[:labels].uniq }
          @atomic_edges = result
        end

        # Removes edges that end at a degree-one vertex (dangling spurs).
        # Such edges cannot bound a face, and leaving them in would make the
        # half-edge traversal walk back over the spur.
        def prune_degree_one(edges)
          adjacency = Hash.new(0)
          edges.each_key do |a, b|
            adjacency[a] += 1
            adjacency[b] += 1
          end

          changed = true
          while changed
            changed = false
            edges.keys.each do |a, b|
              next unless edges.key?([a, b])
              next unless adjacency[a] <= 1 || adjacency[b] <= 1

              edges.delete([a, b])
              adjacency[a] -= 1
              adjacency[b] -= 1
              changed = true
            end
          end
          edges
        end

        def canonical_key(a, b)
          comparison = GeometryUtil.point_key(a, tolerance) <=> GeometryUtil.point_key(b, tolerance)
          comparison <= 0 ? [a, b] : [b, a]
        end

        # Traces all boundary cycles. A cycle is the face on the left of its
        # directed edges.
        def build_cycles
          @cycles = []
          @directed_cycle = {}

          adjacency = {}
          traversable_edges.each_key do |a, b|
            (adjacency[a] ||= []) << b
            (adjacency[b] ||= []) << a
          end
          adjacency.each do |vertex, neighbors|
            neighbors.uniq!
            neighbors.sort_by! { |point| Math.atan2(point[1] - vertex[1], point[0] - vertex[0]) }
          end
          positions = {}
          adjacency.each { |vertex, neighbors| positions[vertex] = neighbors.each_with_index.to_h }

          visited = {}
          traversable_edges.each_key do |a, b|
            [[a, b], [b, a]].each do |direction|
              next if visited[direction]

              ring = []
              directed = []
              edge_keys = []
              current = direction
              loop do
                break if visited[current]

                visited[current] = true
                from, to = current
                ring << from
                directed << [from, to]
                edge_keys << canonical_key(from, to)

                index = positions[to][from]
                break unless index

                previous = adjacency[to][(index - 1) % adjacency[to].size]
                current = [to, previous]
              end
              next if ring.size < 3

              ring << ring.first
              cycle = {
                id: @cycles.size,
                ring: ring,
                directed: directed,
                edges: edge_keys.uniq,
                signed_area: GeometryUtil.signed_area(ring)
              }
              @cycles << cycle
              directed.each { |edge| @directed_cycle[edge] = cycle }
            end
          end

          @cycles
        end

        # Builds faces from boundary cycles. Positive cycles are outer
        # boundaries of bounded faces. A negative cycle is a hole when its
        # smallest strictly-containing cycle is positive; otherwise it is the
        # outer boundary of the unbounded face.
        def build_faces
          positives = @cycles.select { |cycle| cycle[:signed_area] > tolerance }
          negatives = @cycles.select { |cycle| cycle[:signed_area] < -tolerance }

          negatives.each do |negative|
            negative[:hole_of] = smallest_positive_container(negative, positives)
          end

          positive_by_id = positives.to_h { |cycle| [cycle[:id], cycle] }
          holes_by_parent = Hash.new { |hash, key| hash[key] = [] }
          negatives.each do |negative|
            holes_by_parent[negative[:hole_of][:id]] << negative if negative[:hole_of]
          end

          @faces = []
          face_by_cycle_id = {}

          positives.each do |cycle|
            holes = holes_by_parent[cycle[:id]]
            area = cycle[:signed_area] + holes.sum { |hole| hole[:signed_area] }
            next if area <= tolerance

            face = {
              id: @faces.size,
              ring: cycle[:ring],
              holes: holes.map { |hole| hole[:ring] },
              area: area,
              edges: (cycle[:edges] + holes.flat_map { |hole| hole[:edges] }).uniq,
              directed: cycle[:directed] + holes.flat_map { |hole| hole[:directed] },
              point: GeometryUtil.representative_point(
                cycle[:ring],
                holes.map { |hole| hole[:ring] },
                tolerance
              )
            }
            @faces << face
            face_by_cycle_id[cycle[:id]] = face
          end

          @edge_faces = {}
          atomic_edges.each_key do |a, b|
            forward = @directed_cycle[[a, b]]
            backward = @directed_cycle[[b, a]]
            @edge_faces[[a, b]] = {
              left: face_for_cycle(forward, face_by_cycle_id),
              right: face_for_cycle(backward, face_by_cycle_id)
            }
          end

          @faces
        end

        def face_for_cycle(cycle, face_by_cycle_id)
          return nil unless cycle
          return face_by_cycle_id[cycle[:id]]&.fetch(:id) if cycle[:signed_area] > tolerance

          parent = cycle[:hole_of]
          parent ? face_by_cycle_id[parent[:id]]&.fetch(:id) : nil
        end

        def smallest_positive_container(cycle, positives)
          # A clockwise cycle is a hole only when every vertex is strictly
          # inside a positive cycle. For a clockwise cycle that is actually the
          # outer boundary of a union, its vertices lie on the positive
          # boundary, so it is correctly left as the unbounded face.
          candidates = positives.select do |positive|
            next false if coincident_cycles?(cycle, positive)

            cycle[:ring].all? do |vertex|
              GeometryUtil.strict_point_in_ring?(vertex, positive[:ring], tolerance) == true
            end
          end
          candidates.min_by { |positive| positive[:signed_area].abs }
        end

        def coincident_cycles?(first, second)
          first[:edges].sort == second[:edges].sort
        end

        # Returns all split points for two segments, including collinear
        # overlap endpoints.
        def intersections(a, b, c, d)
          ax, ay = a
          bx, by = b
          cx, cy = c
          dx, dy = d

          rx = bx - ax
          ry = by - ay
          sx = dx - cx
          sy = dy - cy
          denominator = (rx * sy) - (ry * sx)
          qpx = cx - ax
          qpy = cy - ay

          if denominator.abs <= tolerance
            return [] unless ((qpx * ry) - (qpy * rx)).abs <= tolerance

            length_squared = (rx * rx) + (ry * ry)
            return [] if length_squared <= tolerance

            t0 = ((qpx * rx) + (qpy * ry)) / length_squared
            t1 = (((dx - ax) * rx) + ((dy - ay) * ry)) / length_squared
            low = [t0, t1].min
            high = [t0, t1].max

            points = []
            points << [ax + (low * rx), ay + (low * ry)] if low >= -tolerance && low <= 1.0 + tolerance
            points << [ax + (high * rx), ay + (high * ry)] if high >= -tolerance && high <= 1.0 + tolerance
            points.map! { |point| GeometryUtil.point_key(point, tolerance) }
            points.uniq
          else
            t = ((qpx * sy) - (qpy * sx)) / denominator
            u = ((qpx * ry) - (qpy * rx)) / denominator
            return [] if t < -tolerance || t > 1.0 + tolerance
            return [] if u < -tolerance || u > 1.0 + tolerance

            [GeometryUtil.point_key([ax + (t * rx), ay + (t * ry)], tolerance)]
          end
        end
      end
    end
  end
end
