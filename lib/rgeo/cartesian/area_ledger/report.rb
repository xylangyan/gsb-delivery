# frozen_string_literal: true

module RGeo
  module Cartesian
    class AreaLedger
      # The result of AreaLedger#compare. Exposes per-layer and per-parcel
      # tables, micro-face detail, per-edge contributions, cross-layer shared
      # edges, and three-way reconciliation.
      class Report
        attr_reader :old, :new, :layers, :batches, :tolerance

        def initialize(old:, new:, layers:, batches:, tolerance:)
          @old = old
          @new = new
          @layers = layers
          @batches = batches
          @tolerance = tolerance
        end

        def layer(layer_id)
          @layers.find { |result| result[:layer_id] == layer_id.to_s }
        end

        def micro_faces(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:micro_faces] }
        end

        def edge_contributions(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:edge_contributions] }
        end

        def face_changes(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:face_changes] }
        end

        def regions(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:regions] }
        end

        def partitions(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:partitions] }
        end

        def old_faces(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:old_faces] }
        end

        def new_faces(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.flat_map { |result| result[:new_faces] }
        end

        def unknown(layer_id = nil)
          results = layer_id ? [layer(layer_id)] : @layers
          results.compact.to_h { |result| [result[:layer_id], result[:unknown]] }
        end

        # Groups identical physical edges across layers. The same physical
        # edge may be digitized with different vertices in each layer, so the
        # edges are re-split at every layer's breakpoints before grouping.
        # Each layer's contribution and allocated delta is apportioned by
        # length; no layer's area is recomputed here.
        def shared_edges
          fragments = edge_contributions.flat_map do |row|
            split_edge_row(row, edge_contributions)
          end
          grouped = fragments.group_by { |fragment| fragment[:edge] }
          grouped.filter_map do |edge, rows|
            layers = rows.group_by { |row| row[:layer_id] }
            next if layers.size < 2

            {
              edge: edge,
              layers: layers.map do |layer_id, layer_rows|
                primary = layer_rows.first
                {
                  layer_id: layer_id,
                  presence: primary[:presence],
                  contribution: primary[:contribution],
                  allocated_area_delta: layer_rows.sum { |row| row[:allocated_area_delta] },
                  allocated_unknown_area: layer_rows.sum { |row| row[:allocated_unknown_area] },
                  left_region: primary[:left] &&
                    (primary[:left][:old_region] || primary[:left][:new_region]),
                  right_region: primary[:right] &&
                    (primary[:right][:old_region] || primary[:right][:new_region])
                }
              end
            }
          end.sort_by { |row| [row[:edge][0], row[:edge][1]] }
        end

        # For each step between arrival prefixes, reports which faces moved
        # out of unknown and which deliveries made that possible.
        def batch_transitions
          return @batch_transitions if defined?(@batch_transitions)

          @batch_transitions = []
          previous = nil
          (@batches + [self]).each do |report|
            if previous
              report.layers.each do |layer|
                previous_layer = previous.layer(layer[:layer_id])
                next unless previous_layer

                @batch_transitions.concat(
                  transitions_for_layer(previous_layer, layer)
                )
              end
            end
            previous = report
          end
          @batch_transitions
        end

        def summary
          totals = Hash.new(0.0)
          @layers.each do |result|
            result[:classes].each { |change_class, area| totals[change_class] += area }
          end
          {
            old_area: @layers.sum { |result| result[:old_area] },
            new_area: @layers.sum { |result| result[:new_area] },
            classes: totals,
            balanced: @layers.all? { |result| result[:reconciliation][:balanced] },
            unknown_area: @layers.sum { |result| result[:unknown][:area] }
          }
        end

        def balanced?
          @layers.all? { |result| result[:reconciliation][:balanced] }
        end

        def to_h
          {
            old: @old,
            new: @new,
            tolerance: @tolerance,
            summary: summary,
            layers: @layers.map do |result|
              {
                layer_id: result[:layer_id],
                layer_kind: result[:layer_kind],
                old_revision: result[:old_revision],
                new_revision: result[:new_revision],
                batch: result[:batch],
                old_area: result[:old_area],
                new_area: result[:new_area],
                classes: result[:classes],
                reconciliation: result[:reconciliation],
                unknown: result[:unknown],
                regions: result[:regions],
                partitions: result[:partitions],
                old_faces: result[:old_faces],
                new_faces: result[:new_faces],
                face_changes: result[:face_changes],
                edge_contributions: result[:edge_contributions]
              }
            end,
            shared_edges: shared_edges,
            batch_transitions: batch_transitions,
            batches: @batches.map { |batch| batch.send(:to_h_without_batches) }
          }
        end

        def to_json(*args)
          require "json"
          JSON.pretty_generate(to_h, *args)
        end

        # Renders a spreadsheet-ready CSV with three table sections:
        # per-region, per-layer, and per-edge. Quoting is done manually so
        # that the ledger does not depend on the csv gem, which is no longer a
        # default gem in Ruby 3.4+.
        def to_csv
          lines = []
          lines << csv_row(%w[table layer region class area])
          @layers.each do |result|
            result[:regions].each do |region|
              region[:classes].each do |change_class, area|
                lines << csv_row(["region", result[:layer_id], region[:region_id],
                                  change_class, format("%.6f", area)])
              end
            end
            result[:classes].each do |change_class, area|
              lines << csv_row(["layer", result[:layer_id], "(whole)",
                                change_class, format("%.6f", area)])
            end
          end
          lines << ""
          lines << csv_row(%w[table layer edge left right contribution])
          edge_contributions.each do |edge|
            lines << csv_row(
              [
                "edge",
                edge[:layer_id],
                edge[:edge].inspect,
                edge[:left] && edge[:left][:old_status],
                edge[:right] && edge[:right][:old_status],
                edge[:contribution]
              ]
            )
          end
          lines.join("\n") + "\n"
        end

        protected

        def to_h_without_batches
          {
            old: @old,
            new: @new,
            summary: summary,
            layers: @layers.map do |result|
              {
                layer_id: result[:layer_id],
                batch: result[:batch],
                old_area: result[:old_area],
                new_area: result[:new_area],
                classes: result[:classes],
                reconciliation: result[:reconciliation],
                unknown: result[:unknown]
              }
            end,
            batch_transitions: batch_transitions
          }
        end

        private

        def csv_row(values)
          values.map { |value| csv_cell(value) }.join(",")
        end

        def csv_cell(value)
          text = value.to_s
          return text unless text.include?(",") || text.include?('"') || text.include?("\n")

          "\"#{text.gsub('"', '""')}\""
        end

        # Splits an edge contribution row at every breakpoint used by any
        # layer, apportioning each layer's numbers by fragment length.
        def split_edge_row(row, all_rows)
          a, b = row[:edge]
          breakpoints = [a, b]
          all_rows.each do |other|
            c, d = other[:edge]
            [c, d].each do |point|
              breakpoints << point if on_segment?(point, a, b)
            end
          end
          ordered = breakpoints.uniq { |point| [point[0].round(12), point[1].round(12)] }
                              .sort_by { |point| distance_from(a, point) }
          total_length = distance(a, b)
          return [row] if ordered.size <= 2 || total_length.zero?

          ordered.each_cons(2).map do |from, to|
            fraction = distance(from, to) / total_length
            row.merge(
              edge: [from, to],
              allocated_area_delta: row[:allocated_area_delta] * fraction,
              allocated_unknown_area: row[:allocated_unknown_area] * fraction
            )
          end
        end

        def on_segment?(point, a, b)
          cross = ((b[0] - a[0]) * (point[1] - a[1])) - ((b[1] - a[1]) * (point[0] - a[0]))
          return false unless cross.abs <= 1e-9

          point[0] >= [a[0], b[0]].min - 1e-9 && point[0] <= [a[0], b[0]].max + 1e-9 &&
            point[1] >= [a[1], b[1]].min - 1e-9 && point[1] <= [a[1], b[1]].max + 1e-9
        end

        def distance(a, b)
          Math.sqrt(((b[0] - a[0])**2) + ((b[1] - a[1])**2))
        end

        def distance_from(origin, point)
          distance(origin, point)
        end

        def transitions_for_layer(previous_layer, current_layer)          previous_faces = previous_layer[:micro_faces].to_h do |face|
            [face[:arrangement_face_id], face]
          end
          newly_known = current_layer[:micro_faces].filter_map do |face|
            old_face = previous_faces[face[:arrangement_face_id]]
            next unless old_face && old_face[:new_status] == :unknown && face[:new_status] != :unknown

            {
              previous_status: old_face[:new_status],
              status: face[:new_status],
              area: face[:area],
              point: face[:point],
              region_id: face[:new_region],
              partition_id: face[:new_partition]
            }
          end
          return [] if newly_known.empty?

          resolved_deliveries = current_layer[:unknown][:resolved_deliveries] -
            previous_layer[:unknown][:resolved_deliveries]
          new_edges = current_layer[:edge_contributions].select do |edge|
            edge[:presence] == "new_only"
          end

          grouped = newly_known.group_by { |face| face[:status] }
          grouped.map do |status, faces|
            {
              layer_id: current_layer[:layer_id],
              from_batch: previous_layer[:batch],
              to_batch: current_layer[:batch],
              previous_status: :unknown,
              status: status,
              area: faces.sum { |face| face[:area] },
              faces: faces,
              resolved_by_deliveries: resolved_deliveries,
              newly_arrived_edges: new_edges.map { |edge| edge[:edge] }
            }
          end
        end
      end
    end
  end
end
