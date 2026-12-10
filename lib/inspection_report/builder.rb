# frozen_string_literal: true

require "set"
require_relative "dimension"
require_relative "raw_point"
require_relative "signoff"
require_relative "evaluator"
require_relative "report"

module InspectionReport
  # 班报构建台账：按版次从实际原始点与获准签单生成不可变 ReportVersion。
  # 补签到来时只重算被涉及的工位，未涉及工位的既签明细对象原样保留。
  class Builder
    attr_reader :points, :criteria, :copy_notices

    def initialize
      @points = []
      @criteria = {}
      @copy_notices = []
    end

    def build_initial(packet, id:, title: nil, shift: nil, created_at: nil)
      @points = packet.effective_points.sort_by { |point| [point.segment.to_s, point.id.to_s] }
      @criteria = resolve_criteria(packet.authoritative_sheets)
      @copy_notices = resolve_copy_notices(packet.copy_sheets, @criteria, @points)
      assemble(
        id: id,
        title: title || "班报 #{id}",
        shift: shift || packet.shift,
        created_at: created_at || now_timestamp,
        parent_id: nil,
        joint_ranges: packet.joint_ranges,
        packet: packet
      )
    end

    def apply_supplement(previous, supplement, id:, title: nil, created_at: nil)
      if @criteria.empty? && !previous.evaluations.empty?
        previous.evaluations.each do |evaluation|
          @criteria[evaluation.segment] = evaluation.criterion if evaluation.criterion
        end
      end
      @copy_notices = previous.ignored_copies.dup if @copy_notices.empty? && !previous.ignored_copies.empty?

      prior_points = @points.empty? ? Array(previous.effective_points) : @points
      @points = merge_points(prior_points, supplement.points)

      merged_criteria = @criteria.dup
      supplement.authoritative_sheets.each do |sheet|
        sheet.entries.each { |criterion| merged_criteria[criterion.segment.to_s] = criterion }
      end
      @criteria = merged_criteria

      @copy_notices = @copy_notices + resolve_copy_notices(supplement.copy_sheets, @criteria, @points)

      affected_segments = affected_segment_ids(previous, supplement)
      segment_points = @points.group_by { |point| point.segment.to_s }
      fresh_stations = evaluate_all_stations(segment_points, @criteria)

      stations = {}
      previous.stations.each do |station_id, station_report|
        fresh = fresh_stations.delete(station_id)
        involved = station_report.segment_ids.any? do |segment|
          affected_segments.include?(segment.to_s)
        end
        stations[station_id] = if involved
                                 fresh || evaluate_station(station_id, segment_points, @criteria)
                               else
                                 station_report
                               end
      end
      fresh_stations.each do |station_id, station_report|
        stations[station_id] = station_report
      end

      evaluations = stations.values.flat_map(&:evaluations)
      ReportVersion.new(
        id: id.to_s,
        title: title || "补签生效版 #{id}",
        shift: previous.shift || supplement.shift,
        created_at: created_at || now_timestamp,
        parent_id: previous.id,
        stations: stations,
        evaluations: evaluations,
        overall_range: RangeSet.from_points(@points),
        ignored_copies: @copy_notices,
        joint_ranges: previous.joint_ranges + supplement.joint_ranges,
        effective_points: @points,
        input_counts: input_counts_for(supplement, @points).merge("version" => id.to_s)
      )
    end

    private

    def resolve_criteria(sheets)
      criteria = {}
      sheets.sort_by { |sheet| sheet.issued_at.to_s }.each do |sheet|
        sheet.entries.each do |criterion|
          criteria[criterion.segment.to_s] = criterion
        end
      end
      criteria
    end

    def resolve_copy_notices(copy_sheets, criteria, _points)
      copy_sheets.flat_map do |sheet|
        sheet.entries.map do |copy_entry|
          match = match_copy(copy_entry, criteria)
          plane_x = copy_entry.legal_interval(Dimension::X)
          plane_y = copy_entry.legal_interval(Dimension::Y)
          {
            "copy_sheet_id" => sheet.id,
            "copy_sheet_kind" => sheet.kind,
            "copy_entry_segment" => copy_entry.segment.to_s,
            "name" => copy_entry.name,
            "plane_range" => {
              Dimension::X => plane_x&.to_h,
              Dimension::Y => plane_y&.to_h
            }.compact,
            "proposed_intervals" => copy_entry.intervals.transform_values(&:to_h),
            "matched_segment" => match&.segment&.to_s,
            "matched_sheet_id" => match&.sheet_id,
            "match_basis" => match ? "same_name_and_plane_range" : nil,
            "disposition" => "ignored_copy",
            "reason" => match ? "同名同平面范围抄件；以真正获准的原测段签单为准，不参与判定"
                             : "抄件无对应获准原测段，不予采信"
          }
        end
      end
    end

    def match_copy(copy_entry, criteria)
      by_segment = criteria[copy_entry.segment.to_s]
      return by_segment if by_segment && copy_entry.same_plane_range?(by_segment)
      criteria.values.find { |criterion| copy_entry.same_plane_range?(criterion) }
    end

    def merge_points(previous_points, supplement_points)
      effective = previous_points.reject(&:copy?)
      by_id = effective.each_with_object({}) { |point, hash| hash[point.id] = point }
      supplement_points.each do |point|
        next if point.copy?
        by_id.delete(point.supersedes) if point.supersedes
        by_id[point.id] = point
      end
      by_id.values.sort_by { |point| [point.segment.to_s, point.id.to_s] }
    end

    def affected_segment_ids(previous, supplement)
      segments = Set.new
      supplement.points.each do |point|
        segments << point.segment.to_s unless point.copy?
      end
      supplement.authoritative_sheets.each do |sheet|
        sheet.entries.each do |criterion|
          segment = criterion.segment.to_s
          segments << segment
          old = previous.segment_evaluation(segment)&.criterion
          segments << segment if old.nil? || !criterion_same?(old, criterion)
        end
      end
      segments
    end

    def criterion_same?(old, new)
      old.work_order == new.work_order &&
        old.name.to_s == new.name.to_s &&
        old.intervals == new.intervals
    end

    def evaluate_all_stations(segment_points, criteria)
      grouped = {}
      segment_ids = (criteria.keys | segment_points.keys).sort
      segment_ids.each do |segment|
        points = segment_points[segment] || []
        evaluation = Evaluator.new.evaluate(segment, points, criteria[segment])
        grouped[evaluation.station] ||= []
        grouped[evaluation.station] << evaluation
      end
      grouped.transform_keys(&:to_s).transform_values do |evaluations|
        StationReport.build(evaluations.first.station, evaluations.sort_by(&:segment), segment_points)
      end
    end

    def evaluate_station(station_id, segment_points, criteria)
      evaluations = []
      segment_points.each do |segment, points|
        next unless station_of(points, segment) == station_id.to_s
        evaluations << Evaluator.new.evaluate(segment, points, criteria[segment])
      end
      criteria.each do |segment, criterion|
        next if segment_points.key?(segment)
        evaluations << Evaluator.new.evaluate(segment, [], criterion)
      end
      StationReport.build(station_id, evaluations.sort_by(&:segment), segment_points)
    end

    def station_of(points, segment)
      stations = points.map(&:station).compact
      return stations.group_by(&:itself).max_by { |_, list| list.size }&.first&.to_s unless stations.empty?
      segment.to_s
    end

    def assemble(id:, title:, shift:, created_at:, parent_id:, joint_ranges:, packet:)
      segment_points = @points.group_by { |point| point.segment.to_s }
      stations = evaluate_all_stations(segment_points, @criteria)
      evaluations = stations.values.flat_map(&:evaluations)
      parent_value = parent_id.nil? ? nil : parent_id.to_s
      ReportVersion.new(
        id: id.to_s,
        title: title,
        shift: shift,
        created_at: created_at,
        parent_id: parent_value,
        stations: stations,
        evaluations: evaluations,
        overall_range: RangeSet.from_points(@points),
        ignored_copies: @copy_notices,
        joint_ranges: joint_ranges,
        effective_points: @points,
        input_counts: input_counts_for(packet, @points)
      )
    end

    def input_counts_for(packet, effective_points)
      {
        "raw_points_received" => packet.points.size,
        "effective_points" => effective_points.size,
        "copy_points_ignored" => packet.points.count(&:copy?),
        "signoff_sheets_received" => packet.sheets.size,
        "authoritative_sheets" => packet.authoritative_sheets.size,
        "copy_sheets_ignored" => packet.copy_sheets.size,
        "joint_ranges" => packet.joint_ranges.size
      }
    end

    def now_timestamp
      Time.now.utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    end
  end
end
