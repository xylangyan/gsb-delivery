# frozen_string_literal: true

module RGeo
  module Cartesian
    class AreaLedger
      # Computes one layer comparison: old revision versus a (possibly
      # partial) new revision. Internal; use AreaLedger#compare.
      class Comparison # :nodoc:
        CHANGE_CLASSES = %i[
          retained gained lost unchanged_water
          old_land_pending old_water_pending unknown
        ].freeze

        attr_reader :layer, :old_revision, :new_revision, :result

        # +full_new_revision+ keeps the arrangement stable across batch
        # prefixes. When nil, +new_revision+ itself is used.
        def initialize(layer:, old_revision:, new_revision:, tolerance:, batch: nil, full_new_revision: nil)
          @layer = layer
          @old_revision = old_revision
          @new_revision = new_revision
          @full_new_revision = full_new_revision || new_revision
          @tolerance = tolerance
          @batch = batch
          @result = compute
        end

        private

        def compute
          old_surface = SurfaceModel.new(@old_revision, @layer.kind, @tolerance)
          full_new_surface = SurfaceModel.new(@full_new_revision, @layer.kind, @tolerance)
          prefix_surface = SurfaceModel.new(@new_revision, @layer.kind, @tolerance)

          # Until a revision has authoritatively declared closed geometry, the
          # agreed old surface remains the working baseline. Open refinements
          # only mark the faces they touch as unknown. An explicit empty
          # polygon is a real declaration of "no land", not a missing arrival.
          new_surface = @new_revision.declares_closed? ? prefix_surface : old_surface

          old_regions = regions_for(@old_revision)
          new_regions = regions_for(@new_revision)
          full_new_regions = regions_for(@full_new_revision)
          old_partitions = partitions_for(@old_revision)
          new_partitions = partitions_for(@new_revision)
          full_new_partitions = partitions_for(@full_new_revision)

          old_open = @old_revision.unresolved_open_segments
          new_open = @new_revision.unresolved_open_segments
          full_new_open = @full_new_revision.unresolved_open_segments

          arrangement = build_arrangement(
            old_surface: old_surface,
            new_surface: full_new_surface,
            old_regions: old_regions,
            new_regions: full_new_regions,
            old_partitions: old_partitions,
            new_partitions: full_new_partitions,
            old_open: old_open,
            new_open: full_new_open
          )

          # Open linework that merely repeats the agreed old boundary is
          # already resolved; it cannot make anything unknown.
          effective_new_open = new_open.reject do |segment|
            GeometryUtil.segment_covered_by?(segment, old_surface.boundary_segments, @tolerance)
          end

          open_old = atomic_keys_for_segments(arrangement, old_open)
          open_new = atomic_keys_for_segments(arrangement, effective_new_open)

          # Only open linework that touches the agreed boundary can be a
          # boundary refinement. A fragment wholly inside an already agreed
          # face cannot move area until it closes, so it must not make that
          # face unknown. Anchoring is decided per chain, not per segment,
          # because the interior segments of an otherwise anchored detour do
          # not themselves touch the boundary.
          anchored_new_open = anchored_chains(effective_new_open, old_surface.rings)
          anchored_old_open = anchored_chains(old_open, old_surface.rings)
          anchored_old = atomic_keys_for_segments(arrangement, anchored_old_open)
          anchored_new = atomic_keys_for_segments(arrangement, anchored_new_open)

          # Open linework cannot close an area by itself. Where an open chain
          # starts and ends on the agreed old boundary, it does define a
          # *pending patch*: the small region between the chain and the old
          # boundary path it would replace. Only that patch is unknown; the
          # rest of the old agreement stays confirmable.
          pending_patches = build_pending_patches(anchored_new_open, old_surface.rings)
          old_pending_patches = build_pending_patches(anchored_old_open, old_surface.rings)

          micro_faces = build_micro_faces(
            arrangement, old_surface, new_surface,
            old_regions, new_regions, old_partitions, new_partitions,
            anchored_old, anchored_new, pending_patches, old_pending_patches
          )

          classes = empty_classes
          micro_faces.each { |face| classes[classify(face)] += face[:area] }

          old_area = old_surface.area
          new_area = new_surface.area
          edge_contributions = build_edge_contributions(arrangement, micro_faces)

          reconciliation = build_reconciliation(
            micro_faces, classes, old_area, new_area, edge_contributions
          )

          {
            layer_id: @layer.id,
            layer_kind: @layer.kind,
            old_revision: @old_revision.id,
            new_revision: @new_revision.id,
            batch: @batch,
            old_area: old_area,
            new_area: new_area,
            classes: classes,
            regions: build_region_report(
              micro_faces, old_surface, new_surface, old_regions, new_regions, classes
            ),
            partitions: build_partition_report(micro_faces, old_partitions, new_partitions),
            old_faces: build_old_face_report(micro_faces, old_surface),
            new_faces: build_new_face_report(micro_faces, new_surface),
            face_changes: build_face_changes(micro_faces),
            micro_faces: micro_faces,
            edge_contributions: edge_contributions,
            unknown: build_unknown(classes, effective_new_open, @new_revision),
            reconciliation: reconciliation
          }
        end

        def regions_for(revision)
          local = @layer.regions_for(revision.id)
          local.empty? ? @layer.default_regions : local
        end

        def partitions_for(revision)
          local = @layer.partitions_for(revision.id)
          local.empty? ? @layer.default_partitions : local
        end

        def build_arrangement(old_surface:, new_surface:, old_regions:, new_regions:,
                              old_partitions:, new_partitions:, old_open:, new_open:)
          arrangement = Arrangement.new(tolerance: @tolerance)

          old_surface.rings.each do |ring|
            ring.each_cons(2) do |a, b|
              arrangement.add_segment(a, b, revision: @old_revision.id, role: :old_surface)
            end
          end
          new_surface.rings.each do |ring|
            ring.each_cons(2) do |a, b|
              arrangement.add_segment(a, b, revision: @new_revision.id, role: :new_surface)
            end
          end

          add_map(arrangement, old_regions, revision: @old_revision.id, role: :old_region)
          add_map(arrangement, new_regions, revision: @new_revision.id, role: :new_region)
          add_map(arrangement, old_partitions, revision: @old_revision.id, role: :old_partition)
          add_map(arrangement, new_partitions, revision: @new_revision.id, role: :new_partition)

          old_open.each do |a, b|
            arrangement.add_segment(a, b, revision: @old_revision.id, role: :old_open)
          end
          new_open.each do |a, b|
            arrangement.add_segment(a, b, revision: @new_revision.id, role: :new_open)
          end
          arrangement
        end

        def add_map(arrangement, map, revision:, role:)
          map.each do |id, geometry|
            GeometryUtil.polygon_components(geometry, @tolerance).each do |shell, holes|
              [shell, *holes].each do |ring|
                ring.each_cons(2) do |a, b|
                  arrangement.add_segment(a, b, revision: revision, role: role, id: id)
                end
              end
            end
          end
        end

        # Canonical atomic edges covered by any of +segments+.
        def atomic_keys_for_segments(arrangement, segments)
          segments.each_with_object({}) do |(a, b), result|
            midpoint = [(a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0]
            arrangement.atomic_edges.each_key do |key|
              next unless GeometryUtil.point_on_segment?(midpoint, key[0], key[1], @tolerance)

              result[key] = true
            end
          end
        end

        # Pending faces are restricted to the pending patch. A face merely
        # touched by an open segment is not enough: the open line must lie on
        # that face's boundary and the face must lie inside the patch bounded
        # by the open chain and the agreed old boundary.
        def build_micro_faces(arrangement, old_surface, new_surface, old_regions, new_regions,
                              old_partitions, new_partitions, open_old, open_new,
                              pending_patches, old_pending_patches)
          arrangement.faces.map do |face|
            point = face[:point]
            old_adjacent = face[:edges].any? { |key| open_old.key?(key) }
            new_adjacent = face[:edges].any? { |key| open_new.key?(key) }

            old_base = old_surface.status(point)
            new_base = new_surface.status(point)

            old_unknown = pending_status(point, old_adjacent, old_pending_patches)
            new_unknown = pending_status(point, new_adjacent, pending_patches)

            {
              layer_id: @layer.id,
              arrangement_face_id: face[:id],
              area: face[:area],
              point: point,
              ring: face[:ring],
              holes: face[:holes],
              edges: face[:edges],
              old_base_status: old_base,
              new_base_status: new_base,
              old_status: old_unknown || old_base,
              new_status: new_unknown || new_base,
              old_region: region_at(point, old_regions),
              new_region: region_at(point, new_regions),
              old_partition: region_at(point, old_partitions),
              new_partition: region_at(point, new_partitions),
              old_face: old_surface.face_at(point),
              new_face: new_surface.face_at(point)
            }
          end
        end

        # Builds closed candidate patches by joining each open chain's
        # endpoints to the agreed boundary. The boundary is split at the
        # projected endpoints, giving two arcs around the old ring; the chain
        # plus the shorter arc is the refinement patch.
        def build_pending_patches(open_segments, boundary_rings)
          return [] if open_segments.empty? || boundary_rings.empty?

          patches = []
          chains(open_segments).each do |chain|
            start_point = chain.first[0]
            end_point = chain.last[1]
            next if GeometryUtil.same_point?(start_point, end_point, @tolerance)

            boundary_rings.each do |ring|
              arcs = split_ring_between(ring, start_point, end_point)
              next if arcs.nil?

              arcs.each do |arc|
                candidate = dedupe_ring(chain_points(chain) + arc)
                next if candidate.size < 4

                normalized = GeometryUtil.normalize_ring(
                  candidate, counter_clockwise: true, tolerance: @tolerance
                )
                area = GeometryUtil.signed_area(normalized).abs
                next if area <= @tolerance

                patches << AreaLedger::Region.new(shell: normalized, tolerance: @tolerance)
              end
            end
          end
          select_patch_pairs(patches)
        end

        # Each chain/ring pair yields two complementary arcs covering the old
        # polygon. Keep only the smaller arc: that is the refinement patch.
        def select_patch_pairs(patches)
          patches.each_with_object([]) do |patch, kept|
            next if kept.any? { |other| adjacent_pair?(other, patch) && other.area < patch.area }

            kept.reject! { |other| adjacent_pair?(other, patch) && patch.area < other.area }
            kept << patch
          end
        end

        def adjacent_pair?(first, second)
          points = first.shell.map { |point| GeometryUtil.point_key(point, @tolerance) }
          other = second.shell.map { |point| GeometryUtil.point_key(point, @tolerance) }
          (points & other).size >= 2
        end

        # Splits a closed ring at two points that lie on it. Returns the two
        # arcs [start..end] and [end..start], or nil if a point is not on the
        # ring.
        def split_ring_between(ring, start_point, end_point)
          start_location = locate_on_ring(ring, start_point)
          end_location = locate_on_ring(ring, end_point)
          return nil unless start_location && end_location

          start_position = start_location[:segment] + start_location[:t]
          end_position = end_location[:segment] + end_location[:t]
          total = ring.size - 1

          start_position -= total if start_position >= total
          end_position -= total if end_position >= total
          return nil if (start_position - end_position).abs <= @tolerance

          [ring_arc(ring, start_position, end_position), ring_arc(ring, end_position, start_position)]
        end

        def locate_on_ring(ring, point)
          ring.each_with_index do |a, index|
            b = ring[(index + 1) % ring.size]
            next unless GeometryUtil.point_on_segment?(point, a, b, @tolerance)

            length = GeometryUtil.distance(a, b)
            t = length.zero? ? 0.0 : GeometryUtil.distance(a, point) / length
            return { segment: index, t: t }
          end
          nil
        end

        # Walks forward around a closed ring from one fractional position to
        # another, wrapping through index 0 when the target is behind the
        # start. Emits every intermediate vertex.
        def ring_arc(ring, from_position, to_position)
          total = ring.size - 1
          span = (to_position - from_position) % total
          span += total if span <= @tolerance

          points = [point_at_position(ring, from_position, total)]
          walked = 0.0
          position = from_position % total
          guard = 0
          while walked < span - @tolerance && guard <= total
            next_vertex = position.floor + 1
            walked_to_vertex = next_vertex - position
            if walked_to_vertex > span - walked + @tolerance
              break
            end

            points << ring[next_vertex % total]
            walked += walked_to_vertex
            position = next_vertex.to_f
            guard += 1
          end

          target = (from_position + span) % total
          points << point_at_position(ring, target, total)
          dedupe_ring(points)
        end

        def point_at_position(ring, position, total)
          position %= total
          index = position.floor
          t = position - index
          return ring[index] if t.abs <= @tolerance

          a = ring[index]
          b = ring[(index + 1) % total]
          [a[0] + ((b[0] - a[0]) * t), a[1] + ((b[1] - a[1]) * t)]
        end

        def dedupe_ring(points)
          result = []
          points.each do |point|
            next if result.any? && GeometryUtil.same_point?(result.last, point, @tolerance)

            result << point
          end
          result
        end

        def chains(segments)
          adjacency = {}
          segments.each do |a, b|
            (adjacency[a] ||= []) << b
            (adjacency[b] ||= []) << a
          end
          used = {}
          result = []
          segments.each do |segment|
            key = segment_key(segment)
            next if used[key]

            chain = [segment]
            used[key] = true
            extend_chain(chain, adjacency, used, direction: :forward)
            extend_chain(chain, adjacency, used, direction: :backward)
            result << chain
          end
          result
        end

        def segment_key(segment)
          a, b = segment
          comparison = GeometryUtil.point_key(a, @tolerance) <=> GeometryUtil.point_key(b, @tolerance)
          comparison <= 0 ? [a, b] : [b, a]
        end

        # Ordered vertices of a chain, without the duplicated joint at each
        # segment boundary.
        def chain_points(chain)
          dedupe_ring(chain.flat_map { |segment| [segment[0], segment[1]] })
        end

        def extend_chain(chain, adjacency, used, direction:)
          loop do
            point = direction == :forward ? chain.last[1] : chain.first[0]
            neighbor = (adjacency[point] || []).find do |candidate|
              segment = direction == :forward ? [point, candidate] : [candidate, point]
              !used[segment_key(segment)]
            end
            break unless neighbor

            segment = direction == :forward ? [point, neighbor] : [neighbor, point]
            used[segment_key(segment)] = true
            direction == :forward ? chain << segment : chain.unshift(segment)
          end
        end

        def region_at(point, map)
          return nil if map.nil? || map.empty?

          map.each do |id, geometry|
            GeometryUtil.polygon_components(geometry, @tolerance).each do |shell, holes|
              return id if GeometryUtil.point_in_polygon?(point, shell, holes, @tolerance)
            end
          end
          nil
        end

        # A face is provisional only when it lies inside a pending patch. If
        # the open line cannot be paired with the agreed boundary, fall back to
        # marking every face it touches. Faces outside the patch keep their
        # already-confirmed old status.
        def on_ring_boundary?(point, rings)
          rings.any? do |ring|
            ring.each_cons(2).any? do |a, b|
              GeometryUtil.point_on_segment?(point, a, b, @tolerance)
            end
          end
        end

        # Returns all segments of chains whose endpoints lie on the agreed
        # boundary. An unanchored chain cannot define a pending patch and is
        # ignored for unknown-area purposes.
        def anchored_chains(segments, rings)
          chains(segments).select do |chain|
            on_ring_boundary?(chain.first[0], rings) && on_ring_boundary?(chain.last[1], rings)
          end.flatten(1)
        end

        def pending_status(point, adjacent_open, patches)
          if patches.empty?
            return :unknown if adjacent_open

            return nil
          end
          patches.any? { |patch| patch.contains?(point) } ? :unknown : nil
        end

        def classify(face)
          if face[:old_status] == :land && face[:new_status] == :land
            :retained
          elsif face[:old_status] == :land && face[:new_status] == :unknown
            :old_land_pending
          elsif face[:old_status] == :water && face[:new_status] == :unknown
            :old_water_pending
          elsif face[:old_status] == :land && face[:new_status] == :water
            :lost
          elsif face[:old_status] == :water && face[:new_status] == :land
            :gained
          elsif face[:old_status] == :water && face[:new_status] == :water
            :unchanged_water
          else
            :unknown
          end
        end

        def empty_classes
          CHANGE_CLASSES.to_h { |name| [name, 0.0] }
        end

        def build_reconciliation(micro_faces, classes, old_area, new_area, edge_contributions)
          old_accounted = classes[:retained] + classes[:lost] + classes[:old_land_pending] +
            classes[:unknown]
          new_unknown_land = micro_faces.sum do |face|
            face[:new_status] == :unknown && face[:new_base_status] == :land ? face[:area] : 0.0
          end
          new_accounted = classes[:retained] + classes[:gained] + new_unknown_land
          allocated = edge_contributions.sum { |edge| edge[:allocated_area_delta] }
          tolerance = [@tolerance * 1000, 1e-7].max

          {
            old_polygon_area: old_area,
            computed_old_area: old_accounted,
            old_delta: old_accounted - old_area,
            new_polygon_area: new_area,
            computed_new_area: new_accounted,
            new_delta: new_accounted - new_area,
            new_known_area: classes[:retained] + classes[:gained],
            new_unknown_land_area: new_unknown_land,
            allocated_delta: allocated,
            expected_delta: new_area - old_area,
            known_delta: classes[:gained] - classes[:lost],
            delta_difference: allocated - (new_area - old_area),
            balanced:
              (old_accounted - old_area).abs <= tolerance &&
              (new_accounted - new_area).abs <= tolerance &&
              (allocated - (new_area - old_area)).abs <= tolerance
          }
        end

        def build_unknown(classes, new_open, revision)
          {
            area: classes[:old_land_pending] + classes[:old_water_pending] + classes[:unknown],
            old_land_pending: classes[:old_land_pending],
            old_water_pending: classes[:old_water_pending],
            open_segments: new_open.map { |a, b| [a, b] },
            resolved_deliveries: revision.deliveries.select(&:effective_closed?).map(&:id)
          }
        end

        def build_region_report(micro_faces, old_surface, new_surface, old_regions, new_regions, classes)
          region_ids = (old_regions.keys + new_regions.keys).uniq
          if region_ids.empty?
            selected = micro_faces
            return [whole_region_row("(whole)", selected, old_surface.area, new_surface.area, classes)]
          end

          rows = region_ids.map do |region_id|
            in_old = micro_faces.select { |face| face[:old_region] == region_id }
            in_new = micro_faces.select { |face| face[:new_region] == region_id }
            selected = (in_old + in_new).uniq { |face| face[:arrangement_face_id] }
            local_classes = empty_classes
            selected.each { |face| local_classes[classify(face)] += face[:area] }

            old_geom_area = map_area(old_regions[region_id])
            new_geom_area = map_area(new_regions[region_id])

            moved = Hash.new(0.0)
            in_old.each do |face|
              next unless face[:old_status] == :land && face[:new_status] == :land
              next if face[:new_region] == region_id

              moved[face[:new_region] || "(unassigned)"] += face[:area]
            end

            old_area = old_geom_area || (local_classes[:retained] + local_classes[:lost] +
              local_classes[:old_land_pending])
            new_area = new_geom_area || (local_classes[:retained] + local_classes[:gained])

            {
              region_id: region_id,
              ring_direction: ring_direction(old_regions[region_id] || new_regions[region_id]),
              old_area: old_area,
              new_area: new_area,
              area_delta: new_area - old_area,
              classes: local_classes,
              moved_to: moved,
              old_face_ids: in_old.map { |face| face[:old_face] }.compact.uniq,
              new_face_ids: in_new.map { |face| face[:new_face] }.compact.uniq,
              reconciled:
                (local_classes[:retained] + local_classes[:lost] + local_classes[:old_land_pending] -
                  old_area).abs <= [@tolerance * 100, 1e-7].max &&
                (local_classes[:retained] + local_classes[:gained] - new_area).abs <=
                  [@tolerance * 100, 1e-7].max
            }
          end

          (new_regions.keys - old_regions.keys).each do |region_id|
            next if rows.any? { |row| row[:region_id] == region_id }

            selected = micro_faces.select { |face| face[:new_region] == region_id }
            local_classes = empty_classes
            selected.each { |face| local_classes[classify(face)] += face[:area] }
            rows << {
              region_id: region_id,
              ring_direction: ring_direction(new_regions[region_id]),
              old_area: 0.0,
              new_area: map_area(new_regions[region_id]) || local_classes[:gained],
              area_delta: map_area(new_regions[region_id]) || local_classes[:gained],
              classes: local_classes,
              moved_to: {},
              old_face_ids: [],
              new_face_ids: selected.map { |face| face[:new_face] }.compact.uniq,
              reconciled: true
            }
          end
          rows
        end

        def whole_region_row(region_id, selected, old_area, new_area, classes)
          local_classes = empty_classes
          selected.each { |face| local_classes[classify(face)] += face[:area] }
          {
            region_id: region_id,
            ring_direction: nil,
            old_area: old_area,
            new_area: new_area,
            classes: local_classes,
            moved_to: {},
            old_face_ids: selected.map { |face| face[:old_face] }.compact.uniq,
            new_face_ids: selected.map { |face| face[:new_face] }.compact.uniq
          }
        end

        def build_partition_report(micro_faces, old_partitions, new_partitions)
          partition_ids = (old_partitions.keys + new_partitions.keys).uniq
          if partition_ids.empty?
            return [whole_partition_row("(whole)", micro_faces)]
          end

          partition_ids.map do |partition_id|
            selected = micro_faces.select { |face| face[:old_partition] == partition_id }
            if selected.empty?
              selected = micro_faces.select { |face| face[:new_partition] == partition_id }
            end
            local_classes = empty_classes
            selected.each { |face| local_classes[classify(face)] += face[:area] }
            {
              partition_id: partition_id,
              old_area: local_classes[:retained] + local_classes[:lost] +
                local_classes[:old_land_pending],
              new_area: local_classes[:retained] + local_classes[:gained],
              classes: local_classes,
              old_face_ids: selected.map { |face| face[:old_face] }.compact.uniq,
              new_face_ids: selected.map { |face| face[:new_face] }.compact.uniq
            }
          end
        end

        def whole_partition_row(partition_id, micro_faces)
          local_classes = empty_classes
          micro_faces.each { |face| local_classes[classify(face)] += face[:area] }
          {
            partition_id: partition_id,
            old_area: local_classes[:retained] + local_classes[:lost] +
              local_classes[:old_land_pending],
            new_area: local_classes[:retained] + local_classes[:gained],
            classes: local_classes,
            old_face_ids: micro_faces.map { |face| face[:old_face] }.compact.uniq,
            new_face_ids: micro_faces.map { |face| face[:new_face] }.compact.uniq
          }
        end

        def map_area(geometry)
          return nil unless geometry

          GeometryUtil.polygon_components(geometry, @tolerance).sum do |shell, holes|
            GeometryUtil.signed_area(shell).abs -
              holes.sum { |hole| GeometryUtil.signed_area(hole).abs }
          end
        end

        def ring_direction(geometry)
          return nil unless geometry

          directions = []
          GeometryUtil.each_polygon(geometry) do |polygon|
            directions << GeometryUtil.signed_area(
              GeometryUtil.line_points(polygon.exterior_ring, @tolerance)
            )
          end
          return nil if directions.empty?

          if directions.all?(&:positive?)
            "ccw"
          elsif directions.all?(&:negative?)
            "cw"
          else
            "mixed"
          end
        end

        def build_old_face_report(micro_faces, old_surface)
          old_surface.faces.map do |face|
            selected = micro_faces.select { |micro| micro[:old_face] == face[:id] }
            local_classes = empty_classes
            selected.each { |micro| local_classes[classify(micro)] += micro[:area] }
            {
              face_id: face[:id],
              area: face[:area],
              status: old_surface.status(face[:point]),
              classes: local_classes,
              region_id: dominant(selected, :old_region),
              partition_id: dominant(selected, :old_partition),
              to_faces: transitions(selected, :new_face, :new_region)
            }
          end
        end

        def build_new_face_report(micro_faces, new_surface)
          new_surface.faces.map do |face|
            selected = micro_faces.select { |micro| micro[:new_face] == face[:id] }
            local_classes = empty_classes
            selected.each { |micro| local_classes[classify(micro)] += micro[:area] }
            {
              face_id: face[:id],
              area: face[:area],
              status: new_surface.status(face[:point]),
              classes: local_classes,
              region_id: dominant(selected, :new_region),
              partition_id: dominant(selected, :new_partition),
              from_faces: transitions(selected, :old_face, :old_region)
            }
          end
        end

        def transitions(faces, key, region_key)
          faces.group_by { |face| face[key] }.map do |other_face, group|
            local_classes = empty_classes
            group.each { |face| local_classes[classify(face)] += face[:area] }
            {
              face_id: other_face,
              area: group.sum { |face| face[:area] },
              classes: local_classes,
              region_id: dominant(group, region_key)
            }
          end.sort_by { |row| [-row[:area], row[:face_id].to_i] }
        end

        def dominant(faces, key)
          totals = Hash.new(0.0)
          faces.each { |face| totals[face[key]] += face[:area] }
          totals.max_by { |_key, area| area }&.first
        end

        def build_face_changes(micro_faces)
          micro_faces.group_by { |face| [face[:old_face], face[:new_face]] }.map do |(old_face, new_face), group|
            local_classes = empty_classes
            group.each { |micro| local_classes[classify(micro)] += micro[:area] }
            {
              from_face: old_face,
              to_face: new_face,
              area: group.sum { |micro| micro[:area] },
              classes: local_classes,
              old_region: dominant(group, :old_region),
              new_region: dominant(group, :new_region),
              old_partition: dominant(group, :old_partition),
              new_partition: dominant(group, :new_partition)
            }
          end.sort_by { |row| [-row[:area], row[:from_face].to_i, row[:to_face].to_i] }
        end

        def build_edge_contributions(arrangement, micro_faces)
          by_id = micro_faces.to_h { |face| [face[:arrangement_face_id], face] }
          edge_count = micro_faces.to_h { |face| [face[:arrangement_face_id], face[:edges].size] }

          # Which revision/delivery each atomic edge actually came from. In a
          # batch view the arrangement is built from the full revision, so an
          # edge that has not arrived yet must not be reported as present.
          edge_arrivals = edge_arrivals(arrangement)

          arrangement.atomic_edges.filter_map do |key, data|
            arrivals = edge_arrivals[key]
            # In a batch view the arrangement contains future surface edges.
            # Drop an edge only when it is a surface edge that has not arrived
            # yet; region-only and partition-only edges must remain because
            # they split a face and therefore take part in delta allocation.
            surface_edge = data[:labels].any? do |label|
              %i[old_surface new_surface].include?(label[:role])
            end
            next if surface_edge && (arrivals.nil? || arrivals.empty?)

            face_ids = arrangement.edge_faces[key]
            left = face_ids[:left] && by_id[face_ids[:left]]
            right = face_ids[:right] && by_id[face_ids[:right]]

            allocated = 0.0
            [left, right].compact.uniq.each do |face|
              count = [edge_count[face[:arrangement_face_id]], 1].max
              delta = (face[:new_base_status] == :land ? face[:area] : 0.0) -
                (face[:old_base_status] == :land ? face[:area] : 0.0)
              allocated += delta / count
            end

            {
              layer_id: @layer.id,
              edge: key,
              left_face: face_ids[:left],
              right_face: face_ids[:right],
              left: side(left),
              right: side(right),
              presence: presence(data, arrivals),
              contribution: contribution(left, right, data, arrivals),
              sources: sources(data),
              arrivals: arrivals,
              allocated_area_delta: allocated,
              allocated_unknown_area: [left, right].compact.uniq.sum do |face|
                face[:new_status] == :unknown ? face[:area] / [edge_count[face[:arrangement_face_id]], 1].max : 0.0
              end
            }
          end.sort_by { |row| [row[:edge][0], row[:edge][1]] }
        end

        # Returns, for each atomic edge, the set of revisions and delivery
        # sequences that contain it. The arrangement's edge geometry may be
        # split at a breakpoint introduced by another edge; each atomic piece
        # inherits any source ring segment that covers it.
        def edge_arrivals(arrangement)
          sources = []
          @old_revision.ring_sources.each do |ring, sequence|
            ring.each_cons(2) do |a, b|
              next if GeometryUtil.same_point?(a, b, @tolerance)

              sources << [a, b, @old_revision.id, sequence, :old_surface]
            end
          end
          if @batch
            @new_revision.ring_sources.each do |ring, sequence|
              ring.each_cons(2) do |a, b|
                next if GeometryUtil.same_point?(a, b, @tolerance)

                sources << [a, b, @new_revision.id, sequence, :new_surface]
              end
            end
          else
            @full_new_revision.ring_sources.each do |ring, sequence|
              ring.each_cons(2) do |a, b|
                next if GeometryUtil.same_point?(a, b, @tolerance)

                sources << [a, b, @new_revision.id, sequence, :new_surface]
              end
            end
          end

          arrangement.atomic_edges.each_with_object({}) do |(key, _data), result|
            midpoint = [(key[0][0] + key[1][0]) / 2.0, (key[0][1] + key[1][1]) / 2.0]
            matching = sources.select do |a, b, _revision, _sequence, _role|
              GeometryUtil.point_on_segment?(midpoint, a, b, @tolerance)
            end
            result[key] = matching.map do |_a, _b, revision, sequence, role|
              { revision: revision, sequence: sequence, role: role }
            end.uniq
          end
        end

        def side(face)
          return nil unless face

          {
            old_status: face[:old_status],
            new_status: face[:new_status],
            old_base_status: face[:old_base_status],
            new_base_status: face[:new_base_status],
            old_region: face[:old_region],
            new_region: face[:new_region],
            old_partition: face[:old_partition],
            new_partition: face[:new_partition],
            old_face: face[:old_face],
            new_face: face[:new_face]
          }
        end

        def presence(data, arrivals)
          roles = data[:labels].map { |label| label[:role] }
          old_boundary = roles.any? { |role| %i[old_surface old_land old_water].include?(role) } ||
            arrivals.any? { |arrival| arrival[:role] == :old_surface }
          new_boundary = roles.any? { |role| %i[new_surface new_land new_water].include?(role) } ||
            arrivals.any? { |arrival| arrival[:role] == :new_surface }
          if old_boundary && new_boundary
            "shared"
          elsif old_boundary
            "old_only"
          elsif new_boundary
            "new_only"
          elsif roles.any? { |role| %i[old_open new_open].include?(role) }
            "open_only"
          else
            "partition_only"
          end
        end

        def sources(data)
          data[:labels].each_with_object({}) do |label, result|
            key = label[:role]
            (result[key] ||= []) << label[:id] if label[:id]
          end
        end

        def contribution(left, right, data, arrivals)
          roles = data[:labels].map { |label| label[:role] }
          if (roles - %i[old_region new_region old_partition new_partition]).empty?
            return roles.any? { |role| role.to_s.include?("partition") } ? "partition_boundary" : "region_boundary"
          end
          if (roles - %i[old_open new_open]).empty?
            return "pending_open_linework"
          end

          faces = [left, right].compact
          return "unbounded" if faces.empty?
          return "pending_unknown" if faces.any? { |face| face[:new_status] == :unknown }

          same_old = faces.map { |face| face[:old_base_status] }.uniq.size == 1
          same_new = faces.map { |face| face[:new_base_status] }.uniq.size == 1

          if faces.size == 1
            return "retained" if faces.first[:old_base_status] == :land &&
                                 faces.first[:new_base_status] == :land
            return "water" if faces.first[:old_base_status] == :water &&
                              faces.first[:new_base_status] == :water
            return "gain" if faces.first[:old_base_status] == :water &&
                             faces.first[:new_base_status] == :land

            return "loss"
          end

          regions_differ = faces.map { |face| face[:old_region] }.uniq.size > 1
          partitions_differ = faces.map { |face| face[:old_partition] }.uniq.size > 1

          if faces.all? { |face| face[:old_base_status] == :land && face[:new_base_status] == :land }
            return "shared_region_boundary" if regions_differ && !partitions_differ
            return "shared_partition_boundary" if partitions_differ && !regions_differ
            return "shared_region_partition_boundary" if regions_differ && partitions_differ

            return "retained"
          end

          if same_old && !same_new
            if faces.all? { |face| face[:old_base_status] == :land && face[:new_base_status] == :water }
              return "loss"
            elsif faces.all? { |face| face[:old_base_status] == :water && face[:new_base_status] == :land }
              return "gain"
            end
          elsif !same_old && same_new
            return "gain" if faces.all? { |face| face[:new_base_status] == :land }
            return "loss" if faces.all? { |face| face[:new_base_status] == :water }
          end

          if faces.all? { |face| face[:old_base_status] == :water && face[:new_base_status] == :water }
            return "water"
          end

          "mixed_change"
        end

        # Classifies points against one revision of one layer.
        #
        # Polygon layers use polygon containment: closed polygons are land,
        # explicit role: :water polygons are water, and orientation is
        # irrelevant. Coastline layers use ring winding: counterclockwise rings
        # add land, clockwise rings add water, so a lake inside an island and
        # an island inside a lake classify correctly.
        class SurfaceModel # :nodoc:
          attr_reader :faces, :rings, :boundary_segments

          def initialize(revision, kind, tolerance)
            @kind = kind
            @tolerance = tolerance
            @land = revision.closed_polygons
            @water = revision.water_polygons
            @rings = build_rings(revision)
            @boundary_segments = @rings.flat_map { |ring| ring.each_cons(2).to_a }
            @faces = build_faces
          end

          def empty?
            @rings.empty?
          end

          def area
            @faces.sum { |face| status(face[:point]) == :land ? face[:area] : 0.0 }
          end

          def face_at(point)
            face = @faces.find do |candidate|
              GeometryUtil.point_in_polygon?(point, candidate[:ring], candidate[:holes], @tolerance)
            end
            face && face[:id]
          end

          def status(point)
            if @kind == :coastline
              coastline_status(point)
            else
              polygon_status(point)
            end
          end

          private

          def build_rings(revision)
            rings = []
            if @kind == :coastline
              # Land rings carry orientation. Explicit water polygons are
              # authoritative exclusions and are added as cut lines too, so
              # they can split micro-faces; their orientation is irrelevant.
              @land_rings = revision.oriented_rings
              rings.concat(@land_rings)
              revision.water_polygons.each do |shell, holes|
                rings << shell
                rings.concat(holes)
              end
            else
              @land_rings = revision.oriented_rings
              [revision.closed_polygons, revision.water_polygons].each do |polygons|
                polygons.each do |shell, holes|
                  rings << shell
                  rings.concat(holes)
                end
              end
            end
            rings.uniq { |ring| ring.map { |point| GeometryUtil.point_key(point, @tolerance) } }
          end

          def build_faces
            arrangement = Arrangement.new(tolerance: @tolerance)
            @rings.each do |ring|
              ring.each_cons(2) { |a, b| arrangement.add_segment(a, b, :boundary) }
            end
            arrangement.faces
          end

          def polygon_status(point)
            in_land = @land.any? do |shell, holes|
              GeometryUtil.point_in_polygon?(point, shell, holes, @tolerance)
            end
            return :water unless in_land

            in_water = @water.any? do |shell, holes|
              GeometryUtil.point_in_polygon?(point, shell, holes, @tolerance)
            end
            in_water ? :water : :land
          end

          def coastline_status(point)
            # Explicit water polygons are authoritative exclusions, regardless
            # of the orientation they were stored with.
            in_water = @water.any? do |shell, holes|
              GeometryUtil.point_in_polygon?(point, shell, holes, @tolerance)
            end
            return :water if in_water

            winding = 0
            @land_rings.each do |ring|
              winding += winding_number(point, ring)
            end
            winding.positive? ? :land : :water
          end

          # Standard winding number. Returns 0 for points on the boundary;
          # representative points never lie on a boundary.
          def winding_number(point, ring)
            return 0 if ring.size < 3

            winding = 0
            ring.each_with_index do |a, index|
              b = ring[(index + 1) % ring.size]
              return 0 if GeometryUtil.point_on_segment?(point, a, b, @tolerance)

              if a[1] <= point[1]
                if b[1] > point[1] && cross(a, b, point).positive?
                  winding += 1
                end
              elsif b[1] <= point[1] && cross(a, b, point).negative?
                winding -= 1
              end
            end
            winding
          end

          def cross(a, b, point)
            ((b[0] - a[0]) * (point[1] - a[1])) - ((point[0] - a[0]) * (b[1] - a[1]))
          end
        end
      end
    end
  end
end
