# frozen_string_literal: true

require_relative "dimension"
require_relative "report"

module InspectionReport
  # 新旧两版核对：从实际明细列出随补签改变的通行判定。
  class VersionDiff
    attr_reader :from_id, :to_id, :segment_changes, :count_deltas,
                :copy_events, :unchanged_segments, :range_changes

    def initialize(old_version, new_version)
      @from_id = old_version.id
      @to_id = new_version.id
      old_map = index_by(old_version.evaluations, &:segment)
      new_map = index_by(new_version.evaluations, &:segment)
      all_segments = (old_map.keys | new_map.keys).sort

      @segment_changes = []
      @range_changes = []
      @unchanged_segments = []

      all_segments.each do |segment|
        old_eval = old_map[segment]
        new_eval = new_map[segment]
        change = compare_segment(segment, old_eval, new_eval)
        if change
          @segment_changes << change
          @range_changes << change[:range_changes] unless change[:range_changes].empty?
        else
          @unchanged_segments << segment
        end
      end

      old_counts = old_version.counts
      new_counts = new_version.counts
      @count_deltas = {
        "total" => new_counts["total"] - old_counts["total"],
        "pass" => new_counts["pass"] - old_counts["pass"],
        "pending" => new_counts["pending"] - old_counts["pending"],
        "returned" => new_counts["returned"] - old_counts["returned"]
      }

      old_copy_keys = old_version.ignored_copies.map { |notice| [notice["copy_sheet_id"], notice["copy_entry_segment"]] }
      @copy_events = new_version.ignored_copies.reject do |notice|
        old_copy_keys.include?([notice["copy_sheet_id"], notice["copy_entry_segment"]])
      end
    end

    def changed_segment_ids
      @segment_changes.map { |change| change[:segment] }
    end

    def status_transitions
      @segment_changes.map do |change|
        {
          "segment" => change[:segment],
          "station" => change[:station],
          "name" => change[:name],
          "from_status" => change[:old_status],
          "to_status" => change[:new_status],
          "from_label" => Dimension.status_label(change[:old_status]),
          "to_label" => Dimension.status_label(change[:new_status])
        }
      end
    end

    def to_h
      {
        "schema" => "inspection-report/diff@1",
        "from_version" => @from_id,
        "to_version" => @to_id,
        "count_deltas" => @count_deltas,
        "segment_changes" => @segment_changes.map { |change| stringify(change) },
        "status_transitions" => status_transitions,
        "copy_events" => @copy_events,
        "unchanged_segment_count" => @unchanged_segments.size,
        "unchanged_segments" => @unchanged_segments
      }
    end

    def to_json(*args)
      require "json"
      JSON.generate(to_h, *args)
    end

    private

    def compare_segment(segment, old_eval, new_eval)
      if old_eval.nil? || new_eval.nil?
        return build_added_or_removed(segment, old_eval, new_eval)
      end

      check_changes = compare_checks(old_eval, new_eval)
      range_changes = compare_ranges(old_eval, new_eval)
      criterion_changed = !criterion_equal?(old_eval.criterion, new_eval.criterion)

      return nil if old_eval.status == new_eval.status &&
                    check_changes.empty? &&
                    range_changes.empty? &&
                    !criterion_changed

      {
        segment: segment,
        station: new_eval.station || old_eval.station,
        name: new_eval.name || old_eval.name,
        old_status: old_eval.status,
        new_status: new_eval.status,
        old_status_label: old_eval.status_label,
        new_status_label: new_eval.status_label,
        status_changed: old_eval.status != new_eval.status,
        criterion_changed: criterion_changed,
        check_changes: check_changes,
        range_changes: range_changes,
        old_detail: old_eval.to_h,
        new_detail: new_eval.to_h
      }
    end

    def build_added_or_removed(segment, old_eval, new_eval)
      evaluation = new_eval || old_eval
      {
        segment: segment,
        station: evaluation.station,
        name: evaluation.name,
        old_status: old_eval&.status,
        new_status: new_eval&.status,
        old_status_label: old_eval&.status_label,
        new_status_label: new_eval&.status_label,
        status_changed: true,
        added: old_eval.nil?,
        removed: new_eval.nil?,
        criterion_changed: false,
        check_changes: [],
        range_changes: [],
        old_detail: old_eval&.to_h,
        new_detail: new_eval&.to_h
      }
    end

    def compare_checks(old_eval, new_eval)
      old_checks = index_by(old_eval.checks, &:condition_id)
      new_checks = index_by(new_eval.checks, &:condition_id)
      (old_checks.keys | new_checks.keys).filter_map do |condition_id|
        old_check = old_checks[condition_id]
        new_check = new_checks[condition_id]
        if old_check.nil? || new_check.nil?
          next {
            "condition_id" => condition_id,
            "dimension" => (new_check || old_check).dimension,
            "change" => old_check.nil? ? "added" : "removed",
            "old_verdict" => old_check&.verdict,
            "new_verdict" => new_check&.verdict
          }
        end

        old_snapshot = check_snapshot(old_check)
        new_snapshot = check_snapshot(new_check)
        next nil if old_snapshot == new_snapshot

        {
          "condition_id" => condition_id,
          "dimension" => new_check.dimension,
          "dimension_label" => Dimension.label(new_check.dimension),
          "old_verdict" => old_check.verdict,
          "new_verdict" => new_check.verdict,
          "old_message" => old_check.message,
          "new_message" => new_check.message,
          "old_actual_range" => old_check.actual_range&.to_h,
          "new_actual_range" => new_check.actual_range&.to_h,
          "old_expected_interval" => old_check.expected&.to_h,
          "new_expected_interval" => new_check.expected&.to_h,
          "old_offending_point_ids" => old_check.offending_points.map(&:id),
          "new_offending_point_ids" => new_check.offending_points.map(&:id)
        }
      end
    end

    def check_snapshot(check)
      [
        check.verdict,
        check.actual_range&.min,
        check.actual_range&.max,
        check.expected&.min,
        check.expected&.max,
        check.offending_points.map(&:id).sort
      ]
    end

    def compare_ranges(old_eval, new_eval)
      changes = []
      Dimension::ALL.each do |dimension|
        old_range = old_eval.actual_ranges[dimension]
        new_range = new_eval.actual_ranges[dimension]
        old_bounds = old_range && [old_range.min, old_range.max]
        new_bounds = new_range && [new_range.min, new_range.max]
        next if old_bounds == new_bounds

        changes << {
          "dimension" => dimension,
          "dimension_label" => Dimension.label(dimension),
          "old_range" => old_range&.to_h,
          "new_range" => new_range&.to_h
        }
      end
      changes
    end

    def criterion_equal?(old_criterion, new_criterion)
      return true if old_criterion.nil? && new_criterion.nil?
      return false if old_criterion.nil? || new_criterion.nil?
      old_criterion.work_order == new_criterion.work_order &&
        old_criterion.name.to_s == new_criterion.name.to_s &&
        old_criterion.intervals == new_criterion.intervals
    end

    def stringify(value)
      case value
      when Hash
        value.each_with_object({}) do |(key, item), result|
          result[key.to_s] = stringify(item)
        end
      when Array then value.map { |item| stringify(item) }
      else value
      end
    end

    def index_by(items)
      items.each_with_object({}) do |item, hash|
        key = yield(item)
        hash[key] = item
      end
    end
  end
end
