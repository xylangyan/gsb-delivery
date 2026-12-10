# frozen_string_literal: true

require_relative "dimension"
require_relative "raw_point"
require_relative "evaluator"

module InspectionReport
  # 一个工位在某一版中的既签明细：其下各原测段的判定与工位范围。
  class StationReport
    attr_reader :station, :label, :evaluations, :range

    def initialize(station:, evaluations:, label: nil, range: nil)
      @station = station.to_s
      @label = label
      @evaluations = evaluations
      @range = range || RangeSet.new
    end

    def self.build(station, evaluations, points_by_segment)
      all_points = evaluations.flat_map do |evaluation|
        points_by_segment[evaluation.segment] || []
      end
      new(
        station: station,
        evaluations: evaluations,
        range: RangeSet.from_points(all_points)
      )
    end

    def segment_ids
      @evaluations.map(&:segment)
    end

    def counts
      ReportVersion.count_evaluations(@evaluations)
    end

    def to_h
      {
        "station" => @station,
        "label" => @label,
        "range" => @range.to_h,
        "counts" => counts,
        "segments" => @evaluations.map(&:to_h)
      }.compact
    end

    def self.from_h(data)
      data = data.to_h
      evaluations = Array(data["segments"]).map { |segment_data| SegmentEvaluation.from_h(segment_data) }
      new(
        station: data["station"],
        label: data["label"],
        evaluations: evaluations,
        range: RangeSet.from_h(data["range"])
      )
    end
  end

  # 一版班报：不可变的核对快照，可整体重开。
  class ReportVersion
    attr_reader :id, :title, :shift, :created_at, :parent_id,
                :stations, :evaluations, :overall_range, :ignored_copies,
                :joint_ranges, :input_counts, :effective_points

    def initialize(attributes = {})
      @id = attributes[:id].to_s
      @title = attributes[:title]
      @shift = attributes[:shift]
      @created_at = attributes[:created_at]
      @parent_id = attributes[:parent_id]
      @stations = attributes[:stations] || {}
      @evaluations = attributes[:evaluations] || @stations.values.flat_map(&:evaluations)
      @overall_range = attributes[:overall_range] || RangeSet.new
      @ignored_copies = attributes[:ignored_copies] || []
      @joint_ranges = attributes[:joint_ranges] || []
      @input_counts = attributes[:input_counts] || {}
      @effective_points = attributes[:effective_points] || []
    end

    def station_report(station)
      @stations[station.to_s]
    end

    def segment_evaluation(segment)
      @evaluations.find { |evaluation| evaluation.segment == segment.to_s }
    end
    alias trace segment_evaluation

    def counts
      self.class.count_evaluations(@evaluations)
    end

    def status_segment_ids(status)
      @evaluations.select { |evaluation| evaluation.status == status }.map(&:segment)
    end

    def station_count
      @stations.size
    end

    def segment_count
      @evaluations.size
    end

    # 计数一律按原测段去重；同一测段多个触发条件只占一个测段。
    def self.count_evaluations(evaluations)
      grouped = evaluations.group_by(&:segment)
      unique = grouped.values.map { |list| list.max_by { |evaluation| evaluation.status } }
      result = {
        Dimension::STATUS_PASS => [],
        Dimension::STATUS_PENDING => [],
        Dimension::STATUS_RETURNED => []
      }
      unique.each { |evaluation| result[evaluation.status]&.push(evaluation.segment) }
      {
        "total" => unique.size,
        "pass" => result[Dimension::STATUS_PASS].size,
        "pending" => result[Dimension::STATUS_PENDING].size,
        "returned" => result[Dimension::STATUS_RETURNED].size,
        "pass_segments" => result[Dimension::STATUS_PASS].sort,
        "pending_segments" => result[Dimension::STATUS_PENDING].sort,
        "returned_segments" => result[Dimension::STATUS_RETURNED].sort
      }
    end

    def to_h
      {
        "schema" => "inspection-report/version@1",
        "id" => @id,
        "title" => @title,
        "shift" => @shift,
        "created_at" => @created_at,
        "parent_id" => @parent_id,
        "station_count" => station_count,
        "segment_count" => segment_count,
        "counts" => counts,
        "overall_range" => @overall_range.to_h,
        "joint_ranges" => @joint_ranges.map(&:to_h),
        "ignored_copies" => @ignored_copies,
        "input_counts" => @input_counts,
        "effective_points" => @effective_points.map(&:to_h),
        "stations" => @stations.sort.map { |_station_id, station_report| station_report.to_h },
        "segments" => @evaluations.map(&:to_h)
      }.compact
    end

    def to_json(*args)
      require "json"
      JSON.generate(to_h, *args)
    end

    def self.from_h(data)
      data = data.to_h
      stations = {}
      Array(data["stations"]).each do |station_data|
        report = StationReport.from_h(station_data)
        stations[report.station] = report
      end
      evaluations = Array(data["segments"]).map { |segment_data| SegmentEvaluation.from_h(segment_data) }
      if evaluations.empty?
        evaluations = stations.values.flat_map(&:evaluations)
      end
      joint_ranges = Array(data["joint_ranges"]).map { |range_data| JointRange.new(range_data) }
      effective_points = Array(data["effective_points"]).map { |point_data| RawPoint.new(point_data) }
      new(
        id: data["id"],
        title: data["title"],
        shift: data["shift"],
        created_at: data["created_at"],
        parent_id: data["parent_id"],
        stations: stations,
        evaluations: evaluations,
        overall_range: RangeSet.from_h(data["overall_range"]),
        ignored_copies: Array(data["ignored_copies"]),
        joint_ranges: joint_ranges,
        input_counts: data["input_counts"] || {},
        effective_points: effective_points
      )
    end
  end
end
