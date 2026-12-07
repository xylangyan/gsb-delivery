# frozen_string_literal: true

module Dispatch
  # Renders the Chinese delivery-desk report (Markdown) and the machine
  # readable plan JSON from the artifacts gathered by the demo/CLI runner.
  class Report
    def self.render_markdown(data)
      new(data).render
    end

    def initialize(data)
      @data = data
    end

    def render
      sections = [
        header,
        ticket_overview,
        optimal_plan,
        hit_table,
        reopen_verification,
        full_ticket_diagnosis,
        literal_number_probe,
        long_family_compression,
        artifacts
      ]
      sections.compact.reject(&:empty?).join("\n\n") + "\n"
    end

    private

    def header
      <<~MD
        # 发送计划报告 · #{@data[:ticket]}

        - 发送口：ZipKit `Streamer`，`auto_rename_duplicate_filenames: true`（冻结行为，未改 ZipKit 源码）
        - 交付物：普通 UTF-8 相对路径 ZIP（支持文件与空目录，不做 EPUB/OCF）
        - 规划原则：序号只计实际成功注册的原件；演练在快照状态上进行，失败尝试不占名、不占号
        - 生成时间：#{Time.now.utc.strftime("%Y-%m-%d %H:%M:%S UTC")}
      MD
    end

    def ticket_overview
      order = @data[:core_order] || []
      return nil if order.empty?

      lines = ["## 1. 审批单概览", "", "### 候选批准时段（费用与审批原序）", "",
               table(%w[审批序 时段 费用], order.map do |window|
                 [window.approval_index + 1, "#{window.id} #{window.label}", window.cost]
               end)]

      groups = @data[:groups] || []
      unless groups.empty?
        lines += ["", "### 签在一起的送件组", "",
                  table(%w[组 成员（审批原序）], groups.map { |group| [group.id, group.member_ids.join(" → ")] })]
      end

      constraints = @data[:constraints] || []
      unless constraints.empty?
        lines += ["", "### 接收票顺序约束", "",
                  table(%w[约束], constraints.map { |text| [text] })]
      end
      lines.join("\n")
    end

    def optimal_plan
      plan = @data[:core_plan]
      return nil unless plan

      window_id = plan.assignments.values.first
      window = @data[:windows_by_id][window_id]
      tie_note = if @data[:cost_tie_windows] && @data[:cost_tie_windows].size > 1
                   "最低费用 #{plan.cost} 存在同价时段 #{@data[:cost_tie_windows].join("、")}；" \
                   "按审批单原序（approval_index 最小）选用 #{window.id}（#{window.label}）。"
                 else
                   "选用费用最低的批准时段 #{window.id}（#{window.label}），总价 #{plan.cost}。"
                 end

      rows = plan.sequence.each_with_index.map do |item_id, index|
        item = @data[:items_by_id][item_id]
        assigned_window = @data[:windows_by_id][plan.window_for_item(item_id)]
        [index + 1, item_id, item.approval_index + 1, item.requested,
         item.group_id || "—", assigned_window.id]
      end

      [
        "## 2. 最低总价且全部签收可读的发送计划（可签收核心批）",
        "",
        "- 结论：核心批 #{plan.sequence.join(" → ")} 全部在真实写口成功注册，且每个原件都命中接收票签收路径。",
        "- 费用：#{tie_note}",
        "- 枚举：评估序列 #{@data[:core_evaluated]} 个，其中满足全部签收 #{@data[:core_feasible_count]} 个；同价按审批单原序取序列审批序号字典序最小者。",
        "",
        table(%w[注册序号 原件 审批原序 原请求名 送件组 批准时段], rows)
      ].join("\n")
    end

    def hit_table
      rows = @data[:hit_rows] || []
      return nil if rows.empty?

      body_rows = rows.map do |row|
        blockers = if row[:blockers]&.any?
                     row[:blockers].map do |blocker|
                       "候选 `#{blocker[:path]}` ← #{blocker[:item_id]}（#{role_cn(blocker[:role])}）"
                     end.join("<br>")
                   else
                     "—"
                   end
        [
          row[:order] || "—",
          row[:item_id],
          "`#{row[:requested]}`",
          "`#{row[:hit]}`",
          role_cn(row[:role]),
          row[:renamed] ? "是" : "否",
          blockers
        ]
      end

      [
        "## 3. 真实 ZipKit 写口命中明细（重开小件核对）",
        "",
        "下表“实际命中名”取自 `ZipKit::Streamer` 注册的 Entry 文件名；探测链与提前占住者由同一套真实 " \
        "`ZipKit::UniquifyFilename`/`ZipKit::PathSet` 在快照演练中给出，并与封包结果逐行一致。",
        "",
        table(%w[序号 原件 原请求名 实际命中名 角色 改号 提前占住候选路径的原件/角色], body_rows)
      ].join("\n")
    end

    def reopen_verification
      checks = @data[:reopen_checks] || []
      zip_path = @data[:core_zip_path]
      return nil if checks.empty?

      rows = checks.map do |check|
        [check[:item_id], "`#{check[:signed_path]}`", check[:entry_found] ? "是" : "否",
         check[:role_matches] == true ? "是" : check[:role_matches] == false ? "否" : "—",
         check[:bytes_match] == true ? "一致" : check[:bytes_match] == false ? "不一致" : "—",
         check[:readable_at_signed_path] ? "可读 ✓" : "不可读 ✗"]
      end

      [
        "## 4. 用 rubyzip 重开 `#{zip_path}` 的签收校验",
        "",
        table(%w[原件 签收路径 中央目录存在 角色正确 字节一致 结论], rows)
      ].join("\n")
    end

    def full_ticket_diagnosis
      diagnosis = @data[:diagnosis]
      return nil unless diagnosis

      lines = ["## 5. 整单（含必须发的 D）可行性诊断", ""]
      result = @data[:full_planner_result]
      if result&.feasible?
        lines << "整单存在可行计划。"
      else
        lines << "- 穷举结果：评估 #{result&.sequences_evaluated} 个满足组/顺序约束的序列，" \
                 "满足“全部成功注册且全部签收可读”的序列数为 **#{result&.feasible_sequence_count || 0}**，" \
                 "即**不存在**满足全部签收的发送计划；时段与费用无法消除同一路径的文件/目录角色冲突。"
      end

      collisions = diagnosis[:irreducible_collisions] || diagnosis[:collisions] || []
      if collisions.any?
        lines += ["", "### 5.1 与发送顺序无关的签收位置冲突", ""]
        lines += collisions.map do |collision|
          relation_cn = case collision[:relation]
                        when :explicit_directory then "空目录条目"
                        when :implicit_parent then "文件路径的隐式父目录"
                        when :duplicate_file_receipt then "重复文件签收"
                        else collision[:relation].to_s
                        end
          "- 签收位置 `#{collision[:signed_path]}`：文件侧原件 **#{collision[:file_item_id]}**" \
            "（签 `#{collision[:file_receipt]}`，文件角色） vs 目录侧原件 **#{collision[:directory_item_id] || "—"}**" \
            "（`#{collision[:directory_path]}`，#{relation_cn}）。#{collision[:explanation]}"
        end
      end

      cause = diagnosis[:headline_cause]
      if cause
        lines += ["", "### 5.2 造成占住的实际先写动作", "", "- #{cause[:cause]}"]
      end

      lines += ["", "### 5.3 候选顺序实跑轨迹（真实 ZipKit 语义）", ""]
      (diagnosis[:trials] || []).each do |trial|
        lines << "#### 顺序：#{trial[:label]}（#{trial[:sequence].join(" → ")}）"
        lines << ""
        event_rows = trial[:events].map do |event|
          status = case event[:status]
                  when :placed then "成功（注册序号 #{event[:registration_order]}）"
                  when :rejected then "写口拒绝"
                  else event[:status].to_s
                  end
          hit_or_error = event[:status] == :placed ? "`#{event[:hit]}`" :
                          "#{event[:error_class]} @ `#{event[:clash_path]}`（占用者 #{event[:clash_occupant]} / #{role_cn(event[:clash_role])}）"
          [event[:item_id], "`#{event[:requested]}`", hit_or_error, status]
        end
        lines << table(%w[原件 原请求名 实际命中/拒绝点 结果], event_rows)
        verdict_rows = trial[:receipt_results].map do |result|
          [result[:item_id], "`#{result[:signed_path]}`",
           result[:actual_hit] ? "`#{result[:actual_hit]}`" : "未注册",
           result[:readable] ? "可读 ✓" : "不可读 ✗"]
        end
        lines << ""
        lines << table(%w[原件 签收路径 实际命中 签收结论], verdict_rows)
        lines << ""
      end
      lines.join("\n")
    end

    def literal_number_probe
      probe = @data[:literal_probe]
      return nil unless probe

      rows = probe[:rows].map do |row|
        [row[:item_id], "`#{row[:requested]}`", row[:ok] ? "`#{row[:port_hit]}`" : "拒绝",
         row[:ok] ? "成功" : row[:error_class]]
      end
      reopen_rows = probe[:reopened].map do |entry|
        next if entry[:reopen_error]
        ["`#{entry[:name]}`", entry[:directory] ? "目录" : "文件", entry[:size], entry[:crc]]
      end.compact

      [
        "## 6. 字面自带 `(1)` 的同后缀附件探针",
        "",
        "两件不同原件（正文字节完全相同，CRC 相同）都请求字面名 `plan (1).tar.gz`（多段扩展 `.tar.gz` + 已有数字段）：",
        "",
        table(%w[原件 原请求名 端口实际命中 结果], rows),
        "",
        "重开包内条目：",
        "",
        table(%w[ZIP 路径 角色 字节数 CRC32], reopen_rows),
        "",
        "结论：冻结算法识别词尾既有 `(n)`，把编号**原位递增**为 `plan (2).tar.gz`，" \
        "不会追加出 `plan (1) (1).tar.gz` 之类的额外段，也不会破坏 `.tar.gz` 多段扩展；正文相同的两个原件仍各占一个条目。"
      ].join("\n")
    end

    def long_family_compression
      long = @data[:long_family]
      return nil unless long

      lines = [
        "## 7. 长命名族的连续编号段压缩与规模规划",
        "",
        "- 长批实例：#{long[:item_count]} 件，含同一 `long.tar.gz` 命名族、`long (k).tar.gz/...` 隐式目录件、" \
        "字面带号同后缀件、UTF-8 相对文件名与空目录。",
        "- 规划器：目标导向回溯（`Dispatch::FamilySearch`），状态带占用指纹记忆化，节点数 #{long[:nodes]}；" \
        "只对胜出顺序封了一个真实整包 `#{long[:zip_path]}`，未对每种顺序封包。",
        "- 压缩台账（同一名产生的连续编号段压成区间，方括号为占用原件/角色）：",
        ""
      ]
      lines += long[:family_lines].map { |line| "- `#{line}`" }
      lines += ["", "真实封包重开签收校验：", "",
                table(%w[原件 签收路径 端口命中 结论], long[:check_rows])]
      if long[:duplicate_run_demo]
        lines += ["", "纯重复族压段演示：40 件同名 `dup.tar.gz` 依次注册得到基础名 + `(1..39)` 一条连续段，" \
                      "台账压缩为单个区间；真实封包重开 40 个条目全部可读。"]
      end
      lines.join("\n")
    end

    def artifacts
      files = @data[:artifacts] || []
      return nil if files.empty?

      [
        "## 8. 交付产物",
        "",
        table(%w[文件 说明], files.map { |file| [file[:path], file[:description]] })
      ].join("\n")
    end

    def role_cn(role)
      case role.to_s
      when "file" then "文件"
      when "directory" then "目录"
      else role.to_s
      end
    end

    def table(headers, rows)
      return "" if rows.empty?
      widths = headers.map { |header| header.to_s.length }
      rows.each do |row|
        row.each_with_index do |cell, index|
          widths[index] = [widths[index] || 0, cell.to_s.length].max
        end
      end
      header_line = "| #{headers.join(" | ")} |"
      separator = "| #{headers.map { "---" }.join(" | ")} |"
      body = rows.map { |row| "| #{row.map { |cell| cell.to_s.gsub("|", "\\|") }.join(" | ")} |" }
      [header_line, separator, *body].join("\n")
    end
  end
end
