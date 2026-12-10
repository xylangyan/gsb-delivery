# frozen_string_literal: true

require_relative "dimension"
require_relative "interval"
require_relative "raw_point"
require_relative "signoff"

module InspectionReport
  # 单个通行条件（某测段、某工单口径下的一个维度区间）的核对结果。
  class CheckResult
    VERDICT_OK = "ok"
    VERDICT_VIOLATION = "violation"
    VERDICT_MISSING = "missing"
    VERDICT_NO_LIMIT = "no_limit"

    attr_reader :condition_id, :dimension, :work_order, :verdict, :message,
                :expected, :actual, :actual_range, :offending_points, :source_point_ids

    def initialize(attributes)
      @condition_id = attributes[:condition_id]
      @dimension = attributes[:dimension]
      @work_order = attributes[:work_order]
      @verdict = attributes[:verdict]
      @message = attributes[:message]
      @expected = attributes[:expected]
      @actual = attributes[:actual]
      @actual_range = attributes[:actual_range]
      @offending_points = attributes[:offending_points] || []
      @source_point_ids = attributes[:source_point_ids] || []
    end

    def ok?
      @verdict == VERDICT_OK
    end

    def problem?
      !ok?
    end

    def to_h
      {
        "condition_id" => @condition_id,
        "dimension" => @dimension,
        "dimension_label" => Dimension.label(@dimension),
        "work_order" => @work_order,
        "verdict" => @verdict,
        "verdict_label" => CheckResult.verdict_label(@verdict),
        "message" => @message,
        "expected_interval" => @expected&.to_h,
        "actual_value" => @actual,
        "actual_range" => @actual_range&.to_h,
        "offending_points" => @offending_points.map(&:to_h),
        "source_point_ids" => @source_point_ids
      }.compact
    end

    def self.verdict_label(verdict)
      case verdict
      when VERDICT_OK then "符合"
      when VERDICT_VIOLATION then "超范围"
      when VERDICT_MISSING then "缺测量"
      when VERDICT_NO_LIMIT then "缺签认区间"
      else verdict.to_s
      end
    end
  end

  # 一个原测段在某一版中的唯一判定结果。一版一段只占一种状态。
  class SegmentEvaluation
    attr_reader :segment, :station, :name, :work_order, :status, :checks,
                :actual_ranges, :criterion, :copy_alerts, :hold_reason

    def initialize(attributes)
      @segment = attributes[:segment]
      @station = attributes[:station]
      @name = attributes[:name]
      @work_order = attributes[:work_order]
      @status = attributes[:status]
      @checks = attributes[:checks] || []
      @actual_ranges = attributes[:actual_ranges] || RangeSet.new
      @criterion = attributes[:criterion]
      @copy_alerts = attributes[:copy_alerts] || []
      @hold_reason = attributes[:hold_reason]
    end

    def pass?
      @status == Dimension::STATUS_PASS
    end

    def pending?
      @status == Dimension::STATUS_PENDING
    end

    def returned?
      @status == Dimension::STATUS_RETURNED
    end

    def satisfied_checks
      @checks.select(&:ok?)
    end

    def violated_checks
      @checks.reject { |check| check.verdict == CheckResult::VERDICT_OK }
             .select { |check| check.verdict == CheckResult::VERDICT_VIOLATION }
    end

    def missing_checks
      @checks.select { |check| check.verdict == CheckResult::VERDICT_MISSING }
    end

    # 本版实际触发（参与判定）的通行条件 id；同一测段多条件只产生这一个测段计数。
    def triggered_condition_ids
      @checks.map(&:condition_id)
    end

    def status_label
      Dimension.status_label(@status)
    end

    def trace
      to_h
    end

    def to_h
      {
        "segment" => @segment,
        "station" => @station,
        "name" => @name,
        "work_order" => @work_order,
        "work_order_label" => Dimension.work_order_label(@work_order),
        "status" => @status,
        "status_label" => status_label,
        "hold_reason" => @hold_reason,
        "legal_intervals" => @criterion&.intervals&.transform_values(&:to_h),
        "signoff_sheet_id" => @criterion&.sheet_id,
        "approval_id" => @criterion&.approval_id,
        "actual_ranges" => @actual_ranges.to_h,
        "plane_corners" => @actual_ranges.plane_corners,
        "checks" => @checks.map(&:to_h),
        "triggered_condition_ids" => triggered_condition_ids,
        "copy_alerts" => @copy_alerts
      }.compact
    end

    def self.from_h(data)
      data = data.to_h
      checks = Array(data["checks"]).map do |check_data|
        check_data = check_data.to_h
        expected = check_data["expected_interval"] ? Interval.from_h(check_data["expected_interval"]) : nil
        actual_range = check_data["actual_range"] ? ValueRange.new(
          check_data["dimension"],
          check_data["actual_range"]["min"],
          check_data["actual_range"]["max"],
          min_point_id: check_data["actual_range"]["min_point_id"],
          max_point_id: check_data["actual_range"]["max_point_id"],
          values: []
        ) : nil
        offending = Array(check_data["offending_points"]).map { |point_data| RawPoint.new(point_data) }
        CheckResult.new(
          condition_id: check_data["condition_id"],
          dimension: check_data["dimension"],
          work_order: check_data["work_order"],
          verdict: check_data["verdict"],
          message: check_data["message"],
          expected: expected,
          actual: check_data["actual_value"],
          actual_range: actual_range,
          offending_points: offending,
          source_point_ids: Array(check_data["source_point_ids"])
        )
      end
      criterion_data = data["legal_intervals"]
      criterion = if criterion_data
                    SegmentCriterion.new(
                      "segment" => data["segment"],
                      "name" => data["name"],
                      "work_order" => data["work_order"],
                      "intervals" => criterion_data,
                      "sheet_id" => data["signoff_sheet_id"],
                      "approval_id" => data["approval_id"]
                    )
                  end
      new(
        segment: data["segment"],
        station: data["station"],
        name: data["name"],
        work_order: data["work_order"],
        status: data["status"],
        checks: checks,
        actual_ranges: RangeSet.from_h(data["actual_ranges"]),
        criterion: criterion,
        copy_alerts: Array(data["copy_alerts"]),
        hold_reason: data["hold_reason"]
      )
    end
  end

  # 逐段核对器：把原测点对到该段自己的签认口径上。
  class Evaluator
    def evaluate(segment_id, points, criterion, station: nil, name: nil, copy_alerts: [])
      segment_points = points.select { |point| point.segment.to_s == segment_id.to_s }
      station ||= segment_points.map(&:station).compact.group_by(&:itself).max_by { |_, list| list.size }&.first
      name ||= criterion&.name || segment_points.map(&:name).compact.find { |value| !value.nil? }

      actual_ranges = RangeSet.from_points(segment_points)

      if criterion.nil?
        return build_unadjudicated(segment_id, station, name, segment_points, actual_ranges, copy_alerts)
      end

      checks = criterion.required_dimensions.map do |dimension|
        check_dimension(dimension, criterion, segment_points, actual_ranges)
      end

      status = classify(checks)
      SegmentEvaluation.new(
        segment: segment_id.to_s,
        station: station.to_s,
        name: name,
        work_order: criterion.work_order,
        status: status,
        checks: checks,
        actual_ranges: actual_ranges,
        criterion: criterion,
        copy_alerts: copy_alerts
      )
    end

    private

    def check_dimension(dimension, criterion, points, actual_ranges)
      condition_id = "COND-#{criterion.segment}-#{dimension}"
      interval = criterion.legal_interval(dimension)
      range = actual_ranges[dimension]

      if interval.nil?
        return CheckResult.new(
          condition_id: condition_id, dimension: dimension, work_order: criterion.work_order,
          verdict: CheckResult::VERDICT_NO_LIMIT,
          message: "签单 #{criterion.sheet_id} 未给出 #{Dimension.label(dimension)} 合法区间",
          actual_range: range
        )
      end

      if range.nil?
        return CheckResult.new(
          condition_id: condition_id, dimension: dimension, work_order: criterion.work_order,
          verdict: CheckResult::VERDICT_MISSING,
          expected: interval,
          message: "原测段缺少#{Dimension.label(dimension)}观测（所需测量缺项，待核）",
          source_point_ids: points.map(&:id)
        )
      end

      offending = range.offending_points(interval, points)
      if offending.any?
        worst = offending.max_by { |point| InspectionReport.coerce_number(point.value_for(dimension)).abs }
        actual_value = worst.value_for(dimension)
        detail = offending.map do |point|
          "#{point.id}=#{point.value_for(dimension)}"
        end.join(", ")
        CheckResult.new(
          condition_id: condition_id, dimension: dimension, work_order: criterion.work_order,
          verdict: CheckResult::VERDICT_VIOLATION,
          expected: interval,
          actual: actual_value,
          actual_range: range,
          offending_points: offending,
          source_point_ids: range.source_point_ids,
          message: "#{Dimension.label(dimension)}实测 #{range.min}~#{range.max}，" \
                   "超出签定范围 #{interval}；超限实际值 #{detail}"
        )
      else
        CheckResult.new(
          condition_id: condition_id, dimension: dimension, work_order: criterion.work_order,
          verdict: CheckResult::VERDICT_OK,
          expected: interval,
          actual: range.max == range.min ? range.min : "#{range.min}~#{range.max}",
          actual_range: range,
          source_point_ids: range.source_point_ids,
          message: "#{Dimension.label(dimension)}实测 #{range.min}~#{range.max} 在签定范围 #{interval} 内"
        )
      end
    end

    def classify(checks)
      if checks.any? { |check| [CheckResult::VERDICT_MISSING, CheckResult::VERDICT_NO_LIMIT].include?(check.verdict) }
        Dimension::STATUS_PENDING
      elsif checks.any? { |check| check.verdict == CheckResult::VERDICT_VIOLATION }
        Dimension::STATUS_RETURNED
      else
        Dimension::STATUS_PASS
      end
    end

    def build_unadjudicated(segment_id, station, name, points, actual_ranges, copy_alerts)
      checks = Dimension::ALL.map do |dimension|
        range = actual_ranges[dimension]
        if range.nil?
          CheckResult.new(
            condition_id: "COND-#{segment_id}-#{dimension}", dimension: dimension, work_order: nil,
            verdict: CheckResult::VERDICT_MISSING,
            message: "无获准签单口径且缺少#{Dimension.label(dimension)}观测",
            source_point_ids: points.map(&:id)
          )
        else
          CheckResult.new(
            condition_id: "COND-#{segment_id}-#{dimension}", dimension: dimension, work_order: nil,
            verdict: CheckResult::VERDICT_NO_LIMIT,
            actual_range: range,
            message: "该原测段没有真正获准的签认口径，抄件不得作为判定依据"
          )
        end
      end
      SegmentEvaluation.new(
        segment: segment_id.to_s,
        station: station&.to_s,
        name: name,
        work_order: nil,
        status: Dimension::STATUS_PENDING,
        checks: checks,
        actual_ranges: actual_ranges,
        criterion: nil,
        copy_alerts: copy_alerts,
        hold_reason: "awaiting_authorized_signoff"
      )
    end
  end
end
