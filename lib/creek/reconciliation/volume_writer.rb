# frozen_string_literal: true

module Creek
  module Reconciliation
    # Renders a Volume as the Creek-reopenable 核对卷 XLSX. The receiving desk
    # sees 甲/乙 side-by-side identity + address + type + value columns; every
    # claim traces to the evidence ledger.
    class VolumeWriter
      MAIN_HEADERS = %w[
        记录ID 变动项 原单号 核对字段 结论 结论说明
        甲·永久编号 甲·工作表 甲·格地址 甲·XML类型 甲·数字格式 甲·原始值 甲·类型判定 甲·核对值
        乙·位置数 乙·主永久编号 乙·主工作表 乙·主格地址 乙·XML类型 乙·数字格式 乙·原始值 乙·类型判定 乙·核对值
        乙·全部实际位置 备注与依据
        修订标记 修订依据
      ].freeze

      EVIDENCE_HEADERS = %w[
        轮次 记录ID 原单号 字段 档案 源文件 日期系统 永久编号 工作表名 rId 部件路径
        格地址 格元素存在 有值 XML类型 样式索引 数字格式ID 格式代码 样式类型
        原始值 语义类型 显示值 原始零 可访问 已撤销 补证 备注
      ].freeze

      def initialize(volume)
        @volume = volume
        @writer = XlsxWriter.new(volume.job.out_path)
      end

      def write(_path = nil)
        build_cover
        build_main_sheet(@volume.first_round, '第一次出件', revision: false) if @volume.first_round
        build_main_sheet(@volume.latest_round, '修订卷', revision: true) if @volume.rounds.size > 1
        build_evidence_ledger
        build_duplicates
        build_unconfirmed
        build_scope_sheets
        build_revision_diff
        build_signoffs
        @writer.write
        @volume.job.out_path
      end

      private

      def build_cover
        sheet = @writer.add_sheet('说明', freeze_header: false)
        job = @volume.job
        sheet.add_row([XlsxWriter.cell('库存盘点 XLSX 两版差异核对卷（Creek 可重开）', :bold_wrap)])
        add_cover_row(sheet, '案件编号', @volume.case_id)
        add_cover_row(sheet, '卷名', @volume.title)
        add_cover_row(sheet, '生成时间', @volume.created_at.iso8601)
        add_cover_row(sheet, '生成工具', "#{Volume::TOOL_NAME} #{Volume::TOOL_VERSION}（Creek #{Creek::VERSION} 流式解析）")
        add_cover_row(sheet, '甲册', "#{job.jia_path}（1900 日期系统）")
        add_cover_row(sheet, '乙册', "#{job.yi_path}（1904 日期系统）")
        add_cover_row(sheet, '发件登记', job.register_path)
        add_cover_row(sheet, '变动单', job.change_paths.join('；'))
        add_cover_row(sheet, '签收记录', job.signoff_paths.join('；') || '（无，第一轮出件）')
        add_cover_row(sheet, '机器侧车', job.json_path)
        add_cover_row(sheet, '核对规则', [
          '1. 以发件登记的工作表永久编号（OOXML sheetId）与原单号对行；同一永久编号下原单号唯一。',
          '2. 新版表可重排、改名；其他永久编号下的同号不合并；归属不唯一时保留原表证据并暂缓。',
          '3. 甲 1900 序号 1462（格式14）与乙 1904 序号 0（格式14）按各自纪元归一为同一天 1904-01-01，判未改。',
          '4. 箱数是普通数量格：甲 1462 与日期序号 1462 仅数字巧合，按数量核对，乙报 0 为真实更正；显式零不得变空白。',
          '5. 两处缺来件值保留原表证据并列未确认；显式零按零保留；空格上的非默认格式只记格式变动，不虚构日期。',
          '6. 乙重复原单号页列出实际两处并暂缓该行；签收撤销重复永久编号并补证后，修订卷只改受影响记录。',
          '7. 暂不可访问且未被撤销的已登记表继续待核；本轮范围与未确认格位见“核对范围/未确认格位”。'
        ].join("\n"))
        sheet.add_row([XlsxWriter.cell('状态图例', :header)])
        Dictionary::STATUS_LABELS.each do |status, label|
          sheet.add_row([status.to_s, XlsxWriter.cell(label, status_style(status))])
        end
      end

      def add_cover_row(sheet, label, value)
        sheet.add_row([XlsxWriter.cell(label, :bold_wrap), XlsxWriter.cell(value.to_s, :wrap)])
      end

      def build_main_sheet(round, name, revision:)
        sheet = @writer.add_sheet(name)
        headers = MAIN_HEADERS.dup
        headers.delete('修订标记') && headers.delete('修订依据') unless revision
        sheet.add_row(headers.map { |header| XlsxWriter.cell(header, :header) })

        round.findings.each do |finding|
          sheet.add_row(main_row(finding, round, revision))
        end
      end

      def main_row(finding, round, revision)
        jia = finding.jia_evidence
        yi_locations = finding.yi_locations
        primary = yi_locations.find { |location| !location.revoked } || yi_locations.first
        yi = primary&.evidence

        row = [
          finding.record_id,
          finding.item.id,
          finding.item.order_no,
          finding.item.field,
          XlsxWriter.cell(Dictionary.status_label(finding.status), status_style(finding.status)),
          XlsxWriter.cell(finding.summary, :wrap),
          identity_value(jia, :permanent_id),
          identity_value(jia, :sheet_name),
          identity_value(jia, :cell),
          identity_value(jia, :raw_type).to_s,
          format_text(jia),
          identity_value(jia, :raw_value),
          type_judgement(jia),
          typed_value_cell(jia),
          yi_locations.size,
          identity_value(yi, :permanent_id),
          identity_value(yi, :sheet_name),
          identity_value(yi, :cell),
          identity_value(yi, :raw_type).to_s,
          format_text(yi),
          identity_value(yi, :raw_value),
          type_judgement(yi),
          typed_value_cell(yi),
          XlsxWriter.cell(all_locations_text(yi_locations), :wrap),
          XlsxWriter.cell(notes_text(finding), :wrap)
        ]

        if revision
          marker, basis = revision_columns(finding, round)
          row << XlsxWriter.cell(marker, finding.changed_vs_first ? :warning : :wrap)
          row << XlsxWriter.cell(basis, :wrap)
        end
        row
      end

      def build_evidence_ledger
        sheet = @writer.add_sheet('逐项证据')
        sheet.add_row(EVIDENCE_HEADERS.map { |header| XlsxWriter.cell(header, :header) })
        @volume.rounds.each do |round|
          round.findings.each do |finding|
            append_evidence_row(sheet, round, finding, :jia, finding.jia_location) if finding.jia_location
            finding.yi_locations.each do |location|
              append_evidence_row(sheet, round, finding, :yi, location)
            end
          end
        end
      end

      def append_evidence_row(sheet, round, finding, role, location)
        evidence = location.evidence
        sheet.add_row([
          round.number,
          finding.record_id,
          finding.item.order_no,
          finding.item.field,
          role == :jia ? '甲册' : '乙册',
          evidence&.source_path,
          evidence&.date_system,
          evidence&.permanent_id,
          evidence&.sheet_name,
          evidence&.rid,
          evidence&.sheet_part,
          evidence&.cell,
          evidence&.exists ? '是' : '否',
          evidence&.has_value ? '是' : '否',
          evidence&.raw_type,
          evidence&.style_index,
          evidence&.num_fmt_id,
          evidence&.format_code,
          evidence&.style_kind,
          evidence&.raw_value,
          evidence&.value_kind,
          evidence&.display_value,
          evidence&.zero_value ? '是' : nil,
          evidence&.readable ? '是' : '否',
          location.revoked ? '是' : nil,
          location.origin&.fetch(:source, nil) == 'supplement' ? '是' : nil,
          XlsxWriter.cell(evidence&.note.to_s, :wrap)
        ])
      end

      def build_duplicates
        sheet = @writer.add_sheet('重复与暂缓')
        headers = %w[轮次 记录ID 原单号 核对字段 结论 位置序号 档案 永久编号 工作表 格地址 值 类型 已撤销]
        sheet.add_row(headers.map { |header| XlsxWriter.cell(header, :header) })
        @volume.rounds.each do |round|
          round.scope[:duplicate_groups].each do |group|
            group[:locations].each_with_index do |location, index|
              sheet.add_row([
                round.number,
                group[:record_id],
                group[:order_no],
                group[:field],
                Dictionary.status_label(group[:status]),
                index + 1,
                '乙册',
                location[:permanent_id],
                location[:sheet_name],
                location[:cell],
                location[:value],
                location[:type],
                location[:revoked] ? '是（签收撤销）' : nil
              ])
            end
          end
        end
      end

      def build_unconfirmed
        sheet = @writer.add_sheet('未确认格位')
        headers = %w[轮次 记录ID 原单号 核对字段 结论状态 档案 永久编号 工作表 格地址 现值 未确认原因]
        sheet.add_row(headers.map { |header| XlsxWriter.cell(header, :header) })
        @volume.rounds.each do |round|
          round.scope[:unconfirmed_positions].each do |position|
            sheet.add_row([
              round.number,
              position[:record_id],
              position[:order_no],
              position[:field],
              Dictionary.status_label(position[:status]),
              position[:role] == :jia ? '甲册' : '乙册',
              position[:permanent_id],
              position[:sheet_name],
              position[:cell],
              position[:value],
              XlsxWriter.cell(position[:reason], :wrap)
            ])
          end
        end
      end

      def build_scope_sheets
        scope_sheet = @writer.add_sheet('核对范围')
        headers = %w[轮次 档案 永久编号 登记名称 登记原单号 状态 实际表名 sheetId rId 部件路径
                     可访问 格元素数 有值格 仅格式格 扫描行数 索引原单行数 错误]
        scope_sheet.add_row(headers.map { |header| XlsxWriter.cell(header, :header) })
        @volume.rounds.each do |round|
          round.scope[:registered_sheets].each do |entry|
            stats = entry[:stats] || {}
            scope_sheet.add_row([
              round.number,
              entry[:role] == :jia ? '甲册' : '乙册',
              entry[:permanent_id],
              entry[:registered_name],
              (entry[:register_order_numbers] || []).join('、'),
              scope_state_label(entry[:state]),
              entry[:sheet_name],
              entry[:sheet_id],
              entry[:rid],
              entry[:part],
              entry[:accessible] ? '是' : '否',
              stats[:cell_elements],
              stats[:valued_cells],
              stats[:style_only_cells],
              stats[:rows_seen],
              entry[:order_rows_indexed],
              XlsxWriter.cell(entry[:error].to_s, :wrap)
            ])
          end
        end

        summary = @writer.add_sheet('范围汇总')
        summary.add_row([XlsxWriter.cell('轮次', :header), XlsxWriter.cell('本轮范围指标', :header)])
        @volume.rounds.each do |round|
          totals = round.scope[:totals]
          summary.add_row([round.label, XlsxWriter.cell(
            "变动项 #{totals[:change_items]}；登记工作表 #{totals[:registered_sheets]}（可访问 #{totals[:accessible_sheets]}，" \
            "不可访问 #{totals[:inaccessible_sheets]}）；流式扫描格元素 #{totals[:cells_scanned]}，" \
            "其中仅格式格 #{totals[:style_only_cells]}；结论分布 #{round.scope[:findings_by_status].inspect}",
            :wrap
          )])
          round.scope[:books].each do |book|
            summary.add_row(["#{round.label}/#{book[:label]}",
                             "#{book[:path]} exists=#{book[:exists]} 可打开=#{book[:available]} " \
                             "日期系统=#{book[:date_system]} 工作表数=#{book[:sheet_count]} #{book[:open_error]}"])
          end
          violations = round.scope[:register][:uniqueness_violations]
          summary.add_row(['登记唯一性违例', violations.empty? ? '无（同一永久编号下原单号唯一）' : violations.inspect])
        end
      end

      def build_revision_diff
        sheet = @writer.add_sheet('修订影响')
        headers = %w[记录ID 原单号 核对字段 第一次出件结论 修订卷结论 结论是否变更 证据/归属是否变更 修订动作 第一次说明 修订说明]
        sheet.add_row(headers.map { |header| XlsxWriter.cell(header, :header) })
        if @volume.revision_diff.empty?
          sheet.add_row(['（无修订轮或无受影响记录）'])
          return
        end
        @volume.revision_diff.each do |diff|
          sheet.add_row([
            diff[:record_id],
            diff[:order_no],
            diff[:field],
            diff[:first_status_label],
            diff[:revision_status_label],
            diff[:status_changed] ? '是' : '否',
            diff[:evidence_changed] ? '是' : '否',
            XlsxWriter.cell(diff[:actions].map { |action| action[:detail] || action[:type] }.join("\n"), :wrap),
            XlsxWriter.cell(diff[:first_summary], :wrap),
            XlsxWriter.cell(diff[:revision_summary], :wrap)
          ])
        end
      end

      def build_signoffs
        sheet = @writer.add_sheet('签收撤销')
        headers = %w[签收记录号 动作 永久编号 原单号 保留永久编号 可读格 补证值 值类型 说明 行号]
        sheet.add_row(headers.map { |header| XlsxWriter.cell(header, :header) })
        signoffs = @volume.latest_round&.scope&.dig(:signoffs, :records) || []
        signoffs.each do |record|
          sheet.add_row([
            record[:signoff_id],
            action_label(record[:action]),
            record[:permanent_id],
            record[:order_no],
            record[:retain_permanent_id],
            record[:cell],
            record[:value],
            record[:value_type],
            XlsxWriter.cell(record[:note], :wrap),
            record[:row]
          ])
        end
      end

      def identity_value(evidence, key)
        return nil unless evidence

        value = evidence.public_send(key)
        value.nil? ? nil : value.to_s
      rescue NoMethodError
        evidence.to_h[key]
      end

      def format_text(evidence)
        return nil unless evidence

        "fmt#{evidence.num_fmt_id}(#{evidence.format_code})"
      end

      def type_judgement(evidence)
        return nil unless evidence

        [evidence.style_kind, evidence.value_kind].compact.uniq.join('/')
      end

      def typed_value_cell(evidence)
        return nil unless evidence
        return XlsxWriter.cell(evidence.display_value, :wrap) if %i[missing inaccessible not_registered absent empty].include?(evidence.value_kind)

        case evidence.value_kind
        when :date
          XlsxWriter.cell(evidence.date_value, :date)
        when :number
          XlsxWriter.cell(evidence.value.is_a?(Integer) ? evidence.value : evidence.numeric_comparable, :integer)
        when :boolean
          evidence.value
        when :time
          XlsxWriter.cell(evidence.time_value || evidence.display_value, :time)
        else
          XlsxWriter.cell(evidence.display_value, :text)
        end
      end

      def all_locations_text(locations)
        locations.map do |location|
          evidence = location.evidence
          revoked = location.revoked ? '【已撤销】' : ''
          source = location.origin&.dig(:source) ? "[#{location.origin[:source]}]" : ''
          "#{source}#{revoked}#{evidence&.permanent_id} #{evidence&.sheet_name} " \
            "#{evidence&.cell}=#{evidence&.display_value}(#{evidence&.semantic_label})"
        end.join("\n")
      end

      def notes_text(finding)
        parts = finding.notes.dup
        finding.revision_actions.each do |action|
          parts << "修订动作:#{action[:detail]}"
        end
        parts.reject(&:empty?).join("\n")
      end

      def revision_columns(finding, round)
        if !finding.revision_touched && !finding.changed_vs_first
          return ['未变（沿用第一次出件）', '—']
        end

        markers = []
        markers << '结论修订' if finding.changed_vs_first
        markers << '证据/归属修订（结论不变）' if finding.revision_touched && !finding.changed_vs_first
        markers << '修订' if markers.empty?
        basis = finding.revision_actions.map { |action| action[:detail] }.join("\n")
        basis = '签收/补证影响本记录' if basis.empty? && finding.revision_touched
        [markers.join('；'), basis]
      end

      def status_style(status)
        case status.to_sym
        when :hold_duplicate, :pending_inaccessible then :hold
        when :missing_incoming, :unattributed, :type_mismatch then :warning
        when :corrected then :bold_wrap
        when :format_only then :wrap
        else :default
        end
      end

      def scope_state_label(state)
        {
          scanned: '已扫描可访问',
          inaccessible_part: '部件不可访问·待核',
          missing_from_workbook: '工作簿无此永久编号'
        }[state] || state.to_s
      end

      def action_label(action)
        { revoke: '撤销', retain: '保留', evidence: '补证', note: '记录' }[action.to_sym] || action.to_s
      end
    end
  end
end
