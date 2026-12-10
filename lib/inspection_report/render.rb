# frozen_string_literal: true

require_relative "dimension"
require_relative "report"
require_relative "diff"

module InspectionReport
  # 把版次与差异渲染成可对账的中文班报文本。
  module Render
    module_function

    def text(version, verbose: false)
      lines = []
      lines << "=" * 72
      lines << "厂房巡检 · 通行稽核班报"
      lines << "版本：#{version.id}#{version.title ? "（#{version.title}）" : ""}"
      lines << "班次：#{version.shift || "-"}    生成时间：#{version.created_at || "-"}"
      lines << "父版本：#{version.parent_id || "无（首版）"}"
      lines << "工位总数：#{version.station_count}    原测段总数：#{version.segment_count}"
      lines << "=" * 72

      lines << ""
      lines << section_title("一、全工位实际范围（由实际原始点生成，角点里程不取零）")
      append_range_lines(lines, version.overall_range, indent: "  ")

      counts = version.counts
      lines << ""
      lines << section_title("二、班报计数（按原测段计；同一测段多个触发条件只占一个测段）")
      lines << "  通过 #{counts["pass"]}    待核 #{counts["pending"]}    退回 #{counts["returned"]}    合计 #{counts["total"]}"
      lines << "  通过测段：#{format_id_list(counts["pass_segments"])}" unless counts["pass_segments"].empty?
      lines << "  待核测段：#{format_id_list(counts["pending_segments"])}" unless counts["pending_segments"].empty?
      lines << "  退回测段：#{format_id_list(counts["returned_segments"])}" unless counts["returned_segments"].empty?

      lines << ""
      lines << section_title("三、通行签单逐段合法区间与签认口径（每数字可查回原测段与触发条件）")
      version.evaluations.sort_by { |evaluation| [evaluation.station.to_s, evaluation.segment] }.each do |evaluation|
        append_evaluation(lines, evaluation, verbose: verbose)
      end

      unless version.joint_ranges.empty?
        lines << ""
        lines << section_title("四、合签范围（仅作对账背景，不替代各段自己的签认口径）")
        version.joint_ranges.each do |joint|
          intervals = joint.intervals.map { |dimension, interval| "#{Dimension.label(dimension)}#{interval}" }.join(" ")
          lines << "  #{joint.id || "JOINT"} #{joint.name || ""} 涉及 #{joint.segments.join("/")}：#{intervals}"
        end
      end

      unless version.ignored_copies.empty?
        heading = version.joint_ranges.empty? ? "四、" : "五、"
        lines << ""
        lines << section_title("#{heading}补签抄件核对（同名同平面范围抄件不参与判定）")
        version.ignored_copies.each { |notice| append_copy_notice(lines, notice) }
      end

      lines << ""
      lines << "-" * 72
      lines << "出件口径：平面工单核 X/Y；沿轨工单加核里程；完整工单再加核高度。"
      lines << "缺所需测量=待核；齐备且各项在各自签定区间内=通过；齐备但超范围=退回；一版一段仅一种状态。"
      lines.join("\n") + "\n"
    end

    def segment_trace(evaluation)
      lines = []
      append_evaluation(lines, evaluation, verbose: true)
      lines.join("\n") + "\n"
    end

    def diff_text(diff)
      lines = []
      lines << "=" * 72
      lines << "班报版本核对：v#{diff.from_id} → v#{diff.to_id}"
      lines << "=" * 72
      deltas = diff.count_deltas
      lines << "计数变化：通过 #{signed(deltas["pass"])}  待核 #{signed(deltas["pending"])}  " \
               "退回 #{signed(deltas["returned"])}  合计 #{signed(deltas["total"])}"
      lines << "未改变判定的测段：#{diff.unchanged_segments.size} 个"

      transitions = diff.status_transitions
      if transitions.empty? && diff.segment_changes.empty?
        lines << "本版没有任何通行判定或明细变化。"
      else
        lines << ""
        lines << "随补签改变的通行判定（从实际明细核对）："
        diff.segment_changes.each do |change|
          lines << ""
          arrow = "#{change[:old_status_label] || "—"} → #{change[:new_status_label] || "—"}"
          lines << "  ● #{change[:segment]}#{change[:name] ? "（#{change[:name]}）" : ""}" \
                   "｜工位 #{change[:station] || "-"}｜判定 #{arrow}"
          change[:check_changes].each do |check|
            lines << "      条件 #{check["condition_id"]}（#{check["dimension_label"] || check["dimension"]}）：" \
                     "#{CheckResult.verdict_label(check["old_verdict"])} → " \
                     "#{CheckResult.verdict_label(check["new_verdict"])}"
            if check["old_actual_range"] && check["new_actual_range"]
              old_range = check["old_actual_range"]
              new_range = check["new_actual_range"]
              lines << "        实测范围 #{format_range_hash(old_range)} → #{format_range_hash(new_range)}"
            end
            if check["old_expected_interval"] != check["new_expected_interval"] && check["new_expected_interval"]
              old_interval = check["old_expected_interval"]
              new_interval = check["new_expected_interval"]
              lines << "        签定区间 #{format_interval_hash(old_interval)} → #{format_interval_hash(new_interval)}"
            end
            if check["old_offending_point_ids"] != check["new_offending_point_ids"]
              lines << "        超限点 #{format_id_list(check["old_offending_point_ids"])} → " \
                       "#{format_id_list(check["new_offending_point_ids"])}"
            end
          end
          change[:range_changes].each do |range_change|
            lines << "      实际范围更正 #{range_change["dimension_label"]}：" \
                     "#{format_range_hash(range_change["old_range"])} → #{format_range_hash(range_change["new_range"])}"
          end
        end
      end

      unless diff.copy_events.empty?
        lines << ""
        lines << "本版新增抄件（均未采信）："
        diff.copy_events.each { |notice| append_copy_notice(lines, notice, indent: "  ") }
      end

      lines << ""
      lines.join("\n") + "\n"
    end

    module_function

    def append_range_lines(lines, range_set, indent: "  ")
      return lines if range_set.nil? || range_set.empty?
      Dimension::ALL.each do |dimension|
        range = range_set[dimension]
        next if range.nil?
        lines << "#{indent}#{Dimension.label(dimension).ljust(6)}[#{range.min}, #{range.max}]" \
                 "  来源点 #{range.source_point_ids.join("/")}"
      end
      corners = range_set.plane_corners
      unless corners.empty?
        corner_text = corners.map do |corner|
          mileage = corner[Dimension::MILEAGE]
          "#{corner["corner"]}(#{corner[Dimension::X]},#{corner[Dimension::Y]})" \
            "里程角标=#{mileage.nil? ? "无观测" : mileage}"
        end.join("；")
        lines << "#{indent}平面包络角点核对（里程角标取实际里程区间端点，来自原测点，不作零值默认）：#{corner_text}"
      end
      lines
    end

    def append_evaluation(lines, evaluation, verbose: false)
      tag = Dimension.status_label(evaluation.status)
      header = "  [#{tag}] #{evaluation.segment}"
      header += " #{evaluation.name}" if evaluation.name
      header += "｜工位 #{evaluation.station}" if evaluation.station
      header += "｜口径=#{Dimension.work_order_label(evaluation.work_order)}" if evaluation.work_order
      header += "｜签单 #{evaluation.criterion&.sheet_id}" if evaluation.criterion&.sheet_id
      header += "｜批准 #{evaluation.criterion&.approval_id}" if evaluation.criterion&.approval_id
      lines << header

      if evaluation.criterion
        intervals = evaluation.criterion.required_dimensions.map do |dimension|
          interval = evaluation.criterion.legal_interval(dimension)
          "#{Dimension.label(dimension)}#{interval || "未约定"}"
        end.join("  ")
        lines << "      合法区间：#{intervals}"
      elsif evaluation.hold_reason
        lines << "      待核原因：#{evaluation.hold_reason}"
      end

      range_parts = Dimension::ALL.filter_map do |dimension|
        range = evaluation.actual_ranges[dimension]
        next nil if range.nil?
        "#{Dimension.label(dimension)}[#{range.min}, #{range.max}]<#{range.source_point_ids.join("/")}>"
      end
      lines << "      实际范围：#{range_parts.join("  ")}" unless range_parts.empty?

      evaluation.checks.each do |check|
        mark = case check.verdict
               when CheckResult::VERDICT_OK then "✓"
               when CheckResult::VERDICT_VIOLATION then "✗ 超限"
               when CheckResult::VERDICT_MISSING then "? 缺项"
               else "! #{CheckResult.verdict_label(check.verdict)}"
               end
        lines << "      条件 #{check.condition_id}：#{mark} #{check.message}"
        if verbose || check.problem?
          check.offending_points.each do |point|
            lines << "          原段核对：#{point.id} 工位=#{point.station} " \
                     "X=#{point.x} Y=#{point.y} 高度=#{point.height || "无"} 里程=#{point.mileage || "无"}"
          end
        end
      end

      evaluation.copy_alerts.each do |alert|
        lines << "      抄件提示：#{alert}"
      end
    end

    def append_copy_notice(lines, notice, indent: "  ")
      plane = notice["plane_range"] || {}
      x = plane[Dimension::X]
      y = plane[Dimension::Y]
      plane_text = if x && y
                     "X[#{x["min"]}, #{x["max"]}] Y[#{y["min"]}, #{y["max"]}]"
                   else
                     "平面范围未给出"
                   end
      proposed = (notice["proposed_intervals"] || {}).map do |dimension, bounds|
        "#{Dimension.label(dimension)}[#{bounds["min"]}, #{bounds["max"]}]"
      end.join(" ")
      lines << "#{indent}忽略抄件 #{notice["copy_sheet_id"]}/#{notice["copy_entry_segment"]}" \
               "“#{notice["name"]}”：同名同平面范围 #{plane_text}"
      lines << "#{indent}  抄件拟报区间：#{proposed}" unless proposed.empty?
      lines << "#{indent}  匹配获准段：#{notice["matched_segment"] || "无"}" \
               "（依据 #{notice["match_basis"] || "无"}）；处置：#{notice["disposition"]} —— #{notice["reason"]}"
    end

    def format_range_hash(range_data)
      return "无" if range_data.nil?
      "[#{range_data["min"]}, #{range_data["max"]}]（来源 #{Array(range_data["source_point_ids"]).join("/")}）"
    end

    def format_interval_hash(interval_data)
      return "无" if interval_data.nil?
      "[#{interval_data["min"]}, #{interval_data["max"]}]"
    end

    def signed(value)
      value.positive? ? "+#{value}" : value.to_s
    end

    def format_id_list(ids, limit: 20)
      ids = Array(ids)
      return "无" if ids.empty?
      return ids.join(", ") if ids.size <= limit
      "#{ids.first(limit).join(", ")} …（共 #{ids.size} 个，完整清单见 YAML/JSON 的 counts 明细）"
    end

    def section_title(title)
      "#{title}\n#{"-" * 60}"
    end
  end
end
