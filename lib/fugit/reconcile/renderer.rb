# frozen_string_literal: true

module Fugit
  module Reconcile

    # Renders a {Report} as a Chinese, terminal-friendly核账 narrative.
    class Renderer

      DIRECTION_CN = {
        'under_sent' => '少发',
        'over_sent' => '多发'
      }.freeze

      KIND_CN = {
        'complete' => '完整回执（原记录表全量）',
        'partial' => '部分回执（仅证明表内时刻已领取）'
      }.freeze

      CONDITION_CN = {
        'dom' => '月日限制命中',
        'dow' => '星期限制命中'
      }.freeze

      def initialize(report)

        @r = report
        @spec = report.spec
      end

      def render

        lines = []
        lines << banner('Fugit 本地核账报告 · 离线重放，未连接调度机')
        lines << "时区固定: UTC；边界策略: #{boundary_policy_cn}"
        range_note =
          case @spec.boundary
          when 'inclusive_end' then '闭区间 [起, 止]'
          when 'fugit_native' then 'Fugit within 原生口径'
          else '半开 [起, 止)'
          end
        lines << "查询范围: #{TimeUtil.iso(@spec.query_start)} → #{TimeUtil.iso(@spec.query_end)}（#{range_note}）"
        lines << ''
        lines << candidate_overview
        lines << ''
        lines << survivors_section
        lines << ''
        lines << excluded_section
        lines << ''
        lines << replay_comparison_section
        lines << ''
        lines << condition_section
        lines << ''
        lines << boundary_section
        lines << ''
        lines << supplement_section
        lines << ''
        lines << summary_section
        lines.join("\n")
      end

      private

      def banner(title)

        bar = '=' * 72
        "#{bar}\n#{title}\n#{bar}"
      end

      def boundary_policy_cn

        case @spec.boundary
        when 'half_open'
          'half_open 半开区间 [起, 止)：起点计入、终点不计（默认，与原生日期窗终点严格小于一致）'
        when 'inclusive_end'
          'inclusive_end 闭区间 [起, 止]：起点终点均计入'
        when 'fugit_native'
          'fugit_native 原样调用 Fugit::Cron#within：起点等值跳过、终点严格排除'
        else
          @spec.boundary
        end
      end

      def candidate_overview

        out = [ '候选原文（逐一重放，原文保留）:' ]
        @r.verdicts.each do |v|
          c = v.candidate
          tz = c.valid? ? "解释时区 #{c.cron.timezone&.name || 'UTC'}" : '解析失败'
          pin = c.utc_pinned ? '；无时区原文已固定 UTC 重放' : ''
          label = c.label ? "（#{c.label}）" : ''
          out << "  - [#{c.id}]#{label} `#{c.source}` — #{tz}#{pin}"
          out << "      解析错误: #{c.parse_error}" if c.parse_error
        end
        out.join("\n")
      end

      def survivors_section

        out = [ section_title("一、能解释所有留档的配置（#{@r.survivors.size} 条）") ]
        if @r.survivors.empty?
          out << '  没有任何候选能同时解释全部留档；请检查候选原文或留档数据。'
          return out.join("\n")
        end
        @r.survivors.each do |v|
          c = v.candidate
          label = c.label ? " #{c.label}" : ''
          out << "  ✓ [#{c.id}]#{label} 原文 `#{c.source}`"
          v.segment_checks.each do |chk|
            out << "      · 段 #{chk[:segment_id]}（#{KIND_CN[chk[:kind]]}）" \
                   "归档 #{chk[:archived_moments].size} 个时刻，全部在重放中命中"
          end
        end
        out.join("\n")
      end

      def excluded_section

        out = [ section_title('二、被排除的配置与可复核证据') ]
        excluded = @r.excluded
        if excluded.empty?
          out << '  无被排除项。'
          return out.join("\n")
        end

        excluded.each do |v|
          c = v.candidate
          label = c.label ? " #{c.label}" : ''
          if !v.valid?
            out << "  ✗ [#{c.id}]#{label} `#{c.source}` — 候选原文无法被 Fugit 解析：#{c.parse_error}"
            next
          end

          ev = v.evidence
          dir_cn = ev ? DIRECTION_CN[ev[:direction]] : '矛盾'
          out << "  ✗ [#{c.id}]#{label} 原文 `#{c.source}`"
          if ev
            phrase = TimeUtil.date_phrase(EtOrbi.parse(ev[:moment]))
            out << "      附证据（#{dir_cn}，可复核）: #{ev[:moment]}（#{phrase}）"
            out << "        出自留档段 #{ev[:segment_id]}（#{KIND_CN[ev[:segment_kind]]}）；" \
                   "#{evidence_reason(ev)}"
            if ev[:condition] && ev[:condition][:matched_conditions].any?
              tags = ev[:condition][:matched_conditions].map { |k| CONDITION_CN[k] }.join(' + ')
              out << "        该重放时刻的日期条件: #{tags}（同一发生只算一窗）"
            end
          end

          v.segment_checks.each do |chk|
            if chk[:kind] == 'complete'
              (chk[:under_sent] || []).each do |d|
                out << "      · 段 #{chk[:segment_id]} 完整表内有、规则未重放（少发）: " \
                       "#{d[:iso]}（#{TimeUtil.date_phrase(EtOrbi.parse(d[:iso]))}）"
              end
              (chk[:over_sent] || []).each do |d|
                tags = condition_tags(d[:conditions])
                out << "      · 段 #{chk[:segment_id]} 完整表无、规则重放多出（多发）: " \
                       "#{d[:iso]}（#{TimeUtil.date_phrase(EtOrbi.parse(d[:iso]))}）#{tags}"
              end
            else
              (chk[:proven_but_missing] || []).each do |d|
                out << "      · 段 #{chk[:segment_id]} 部分回执证明已领取、规则未重放（少发）: " \
                       "#{d[:iso]}（#{TimeUtil.date_phrase(EtOrbi.parse(d[:iso]))}）"
              end
              extra = chk[:unproven_predicted] || []
              if extra.any?
                out << "      · 段 #{chk[:segment_id]} 部分回执未列、但规则会重放的窗 " \
                       "#{extra.size} 个（无回执 ≠ 多发证据，保留不计矛盾）"
              end
            end
          end
        end
        out.join("\n")
      end

      def evidence_reason(ev)

        case ev[:direction]
        when 'under_sent'
          if ev[:segment_kind] == 'complete'
            '完整回执原表记录了该领取时刻，而候选重放没有对应窗，即该规则确实少发。'
          else
            '部分回执表内明确列有该领取时刻，候选重放却没有对应窗，即该规则确实少发。'
          end
        when 'over_sent'
          '完整回执原表是全量记录，其中没有该时刻，而候选重放会在此时触发，即该规则确实多发。'
        else
          '候选与留档矛盾。'
        end
      end

      def replay_comparison_section

        out = [ section_title('三、候选原生触发对比（Fugit 重放，UTC 查询范围）') ]
        @r.verdicts.each do |v|
          c = v.candidate
          out << "  [#{c.id}] `#{c.source}`#{c.label ? "（#{c.label}）" : ''}"
          if !v.valid?
            out << "      （解析失败，无重放）"
            next
          end
          if v.query_table.empty?
            out << '      查询范围内无触发'
            next
          end
          v.query_table.each do |d|
            out << "      #{d[:iso]}  #{d[:weekday_cn]}  #{date_tag(d)}  #{condition_tags(d[:conditions])}"
          end
        end
        out.join("\n")
      end

      def condition_section

        dual = []
        @r.verdicts.each do |v|
          next unless v.valid?
          v.query_table.each do |d|
            if d[:conditions][:matched_conditions] == %w[dom dow]
              dual << "    - [#{v.candidate.id}] `#{v.candidate.source}` @ #{d[:iso]}" \
                      "（#{TimeUtil.date_phrase(EtOrbi.parse(d[:iso]))}）"
            end
          end
        end

        out = [ section_title('四、月日 + 星期双限制命中的计窗约定') ]
        out << '  当一次发生同时命中月日限制与星期限制（如月末恰为星期一），Fugit 只产出一个时刻，'
        out << '  核账也只计一个采集窗，并标注命中的日期条件（dom / dow / dom+dow）。'
        if dual.any?
          out << '  本查询范围内的双命中发生:'
          out.concat(dual)
        else
          out << '  本查询范围内没有双命中发生。'
        end
        out.join("\n")
      end

      def boundary_section

        out = [ section_title('五、回执边界约定与起点/终点核对') ]
        out << '  约定: 每段回执与查询范围一律按 UTC 半开窗口 [start, end) 处理，' \
               '与 Fugit 原生日期窗口 `Cron#within` 的终点严格排除（`t < end`）一致；'
        out << '  重放锚点取 start 前一秒，因此恰在窗口起点的发生会被计入，恰在终点的发生不计入。'
        out << '  下表三列表示“若有候选发生恰在该边界”时各口径是否计入（审计 JSON 另列触发候选）:'
        out << ''
        @r.boundary_audit.each do |e|
          hits = e[:candidates_firing_at_edge]
          hit_s = hits.empty? ? '无候选在该边界触发' : "恰在该边界触发的候选: #{hits.join(', ')}"
          out << "  · #{e[:window_label]} #{e[:edge]}=#{e[:instant]} — #{hit_s}"
          out << "      计入口径: half_open=#{e[:counted][:half_open] ? '计' : '不计'}，" \
                 "inclusive_end=#{e[:counted][:inclusive_end] ? '计' : '不计'}，" \
                 "fugit_native=#{e[:counted][:fugit_native] ? '计' : '不计'}"
        end
        out.join("\n")
      end

      def supplement_section

        out = [ section_title('六、补查窗裁决') ]
        if @r.supplement_analyses.empty?
          out << '  未给定补查窗。仍有多条留存时，可在 spec 中提供 supplement.start/end 后重跑。'
          return out.join("\n")
        end

        @r.supplement_analyses.each_with_index do |s, i|
          win = s.to_h[:window]
          out << "  补查窗 #{i + 1}: #{win[:start]} → #{win[:end]}（UTC）"
          if @r.survivors.size <= 1
            out << "  当前仅 #{@r.survivors.size} 条配置留存，无需区分；该窗内留存规则的共同重放时刻:"
            if s.common_occurrences.empty? && s.earliest.nil?
              out << '    （窗内无发生）'
            else
              (s.common_occurrences || s.distinctions.map { |d| d[:moment] }).each do |m|
                out << "    - #{m}"
              end
            end
            next
          end

          if s.earliest
            d = s.earliest
            out << "  最早能区分两条留存规则的实际时刻: #{d[:moment]}（#{TimeUtil.date_phrase(EtOrbi.parse(d[:moment]))}）"
            out << "    此刻触发的原规则:"
            d[:firing].each { |f| out << "      + [#{f[:id]}] `#{f[:source]}`" }
            out << '    此刻不触发的原规则:'
            d[:not_firing].each { |f| out << "      - [#{f[:id]}] `#{f[:source]}`" }
            out << '    被该时刻区分的原规则对:'
            d[:rule_pairs].each { |a, b| out << "      * `#{a}`  vs  `#{b}`" }
            if s.distinctions.size > 1
              out << "    补查窗内后续区分时刻还有 #{s.distinctions.size - 1} 个（见 JSON 输出 distinctions）。"
            end
          else
            out << '  所有留存规则在该补查窗内的重放完全一致，按共同发生给出明文:'
            out << ''
            out << s.plaintext.each_line.map { |line| '    ' + line.chomp }.join("\n")
          end
        end
        out.join("\n")
      end

      def summary_section

        out = [ section_title('七、核账结论') ]
        if @r.survivors.any?
          out << '  能解释所有留档的配置（规则原文各保留）:'
          @r.survivors.each do |v|
            out << "    ✓ [#{v.candidate.id}] `#{v.candidate.source}`"
          end
        else
          out << '  没有配置能解释全部留档。'
        end
        if @r.excluded.any?
          out << '  已排除:'
          @r.excluded.each do |v|
            why = v.valid? ? (v.evidence ? "#{DIRECTION_CN[v.evidence[:direction]]}证据 #{v.evidence[:moment]}" : '矛盾') : '解析失败'
            out << "    ✗ [#{v.candidate.id}] `#{v.candidate.source}`（#{why}）"
          end
        end
        out.join("\n")
      end

      private

      def section_title(title)

        "\n#{title}\n#{'─' * [ title.length, 60 ].max}"
      end

      def condition_tags(conditions)

        return '' unless conditions.is_a?(::Hash)
        tags = conditions[:matched_conditions] || []
        return '' if tags.empty?
        if tags == %w[dom dow]
          '〔月日+星期双命中，只计一窗〕'
        else
          '〔' + tags.map { |k| CONDITION_CN[k] }.join('+') + '〕'
        end
      end

      def date_tag(d)

        f = d[:fact] || d
        bits = []
        bits << '月末' if f[:month_end]
        bits << "最后#{f[:weekday_cn]}" if f[:last_weekday_of_month]
        bits.empty? ? "#{f[:month_day]}日" : bits.join('·')
      end
    end
  end
end
