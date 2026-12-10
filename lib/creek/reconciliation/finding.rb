# frozen_string_literal: true

module Creek
  module Reconciliation
    Location = Struct.new(:evidence, :revoked, :origin, keyword_init: true) do
      def to_h
        { evidence: evidence&.to_h, revoked: revoked ? true : false, origin: origin }
      end
    end

    LocationSet = Struct.new(:role, :locations, :state, keyword_init: true) do
      def active_locations
        locations.reject(&:revoked)
      end
    end

    # One row of the receiving-desk reconciliation volume.
    class Finding
      attr_accessor :record_id, :round, :item, :status, :comparison_kind, :summary,
                    :notes, :jia_location, :yi_locations, :revision_actions,
                    :changed_vs_first, :revision_touched, :duplicate_order

      def initialize(record_id:, round:, item:, status:, comparison_kind:, summary:,
                     notes: [], jia_location: nil, yi_locations: [], revision_actions: [])
        @record_id = record_id
        @round = round
        @item = item
        @status = status
        @comparison_kind = comparison_kind
        @summary = summary
        @notes = notes
        @jia_location = jia_location
        @yi_locations = yi_locations
        @revision_actions = revision_actions
        @changed_vs_first = false
        @revision_touched = false
        @duplicate_order = false
      end

      def jia_evidence
        @jia_location&.evidence
      end

      def yi_evidences
        @yi_locations.map(&:evidence).compact
      end

      def to_h
        {
          record_id: @record_id,
          round: @round,
          change_item_id: @item.id,
          order_no: @item.order_no,
          field: @item.field,
          field_key: @item.field_key.to_s,
          status: @status,
          status_label: Dictionary.status_label(@status),
          comparison_kind: @comparison_kind,
          summary: @summary,
          notes: @notes,
          duplicate_order: @duplicate_order,
          changed_vs_first: @changed_vs_first,
          revision_touched: @revision_touched,
          revision_actions: @revision_actions,
          jia: @jia_location&.to_h,
          yi_locations: @yi_locations.map(&:to_h)
        }
      end
    end

    # Pure semantic comparison of resolved evidence. Date cells are normalized
    # through their own epoch; quantity cells are compared as numbers even when a
    # count happens to equal a date serial.
    class Evaluator
      DATE_KINDS = %i[date time date_time].freeze
      EMPTY_KINDS = %i[empty absent].freeze
      UNCONFIRMED_KINDS = %i[missing inaccessible not_registered].freeze

      def evaluate(item, jia_set, yi_set, round_number)
        actions = collect_revision_actions(yi_set)
        jia_location = jia_set.locations.first
        yi_locations = yi_set.locations

        if yi_set.state == :inaccessible || all_locations_inaccessible?(yi_set)
          return pending_inaccessible(item, jia_location, yi_locations, actions, round_number)
        end

        active_yi = yi_set.active_locations
        if active_yi.empty?
          return unattributed(item, jia_location, yi_locations, actions, round_number,
                              '签收撤销后该单号在乙册已无有效归属页')
        end

        located_yi = active_yi.select { |location| location.evidence && location.evidence.exists }
        if located_yi.size >= 2 && duplicate_values_conflict?(located_yi)
          return duplicate_hold(item, jia_location, yi_locations, located_yi, actions, round_number)
        end

        yi_location = located_yi.first || active_yi.first
        jia_evidence = jia_location&.evidence
        yi_evidence = yi_location&.evidence

        finding = compare_pair(item, jia_location, yi_location, actions, round_number, yi_locations)
        if located_yi.size >= 2
          finding.duplicate_order = true
          others = located_yi.drop(1).map { |location| address_of(location.evidence) }
          finding.notes << "同一原单号在乙册另有实际位置: #{others.join('；')}，均已逐处列证"
        end
        finding
      end

      private

      def compare_pair(item, jia_location, yi_location, actions, round_number, all_yi_locations = nil)
        yi_locations = all_yi_locations || [yi_location].compact
        jia = jia_location&.evidence
        yi = yi_location&.evidence

        if item.field_key.to_sym == :format_trace || item.field_key.to_s == 'format_trace'
          return format_comparison(item, jia_location, yi_location, actions, round_number, yi_locations)
        end

        if yi.nil? || yi.value_kind == :missing
          return missing_incoming(item, jia_location, yi_location, actions, round_number, yi_locations)
        end

        if jia.nil? || jia.value_kind == :not_registered
          return Finding.new(
            record_id: item.id, round: round_number, item: item,
            status: :unattributed, comparison_kind: :no_archive_record,
            summary: "甲册登记中找不到原单号 #{item.order_no} 的归属，保留乙册证据待核",
            notes: [evidence_note(yi)], jia_location: jia_location,
            yi_locations: yi_locations, revision_actions: actions
          )
        end

        if jia.value_kind == :inaccessible || yi.value_kind == :inaccessible
          return pending_inaccessible(item, jia_location, yi_locations, actions, round_number)
        end

        if jia.value_kind == :missing
          return Finding.new(
            record_id: item.id, round: round_number, item: item,
            status: :unattributed, comparison_kind: :missing_original,
            summary: "甲册 #{address_of(jia)} 无原值可核，乙册值为 #{yi.display_value}，保留原表证据",
            notes: [], jia_location: jia_location, yi_locations: yi_locations,
            revision_actions: actions
          )
        end

        if EMPTY_KINDS.include?(jia.value_kind) || EMPTY_KINDS.include?(yi.value_kind)
          return empty_presence(item, jia_location, yi_location, actions, round_number, yi_locations)
        end

        jia_key = jia.semantic_key
        yi_key = yi.semantic_key
        format_notes = format_difference_notes(jia, yi)

        if same_semantic?(jia, yi, jia_key, yi_key)
          date_identity = date_identity?([jia, yi])
          summary =
            if date_identity
              date_identity_summary(item, jia, yi)
            else
              "字段 #{item.field} 两版语义一致：#{jia.display_value}（#{jia.semantic_label}）" \
                " ＝ #{yi.display_value}（#{yi.semantic_label}）"
            end
          Finding.new(
            record_id: item.id, round: round_number, item: item,
            status: :unchanged, comparison_kind: date_identity ? :date_system_identity : :value_equal,
            summary: summary, notes: format_notes, jia_location: jia_location,
            yi_locations: yi_locations, revision_actions: actions
          )
        elsif compatible_kinds?(jia, yi)
          summary = correction_summary(item, jia, yi)
          Finding.new(
            record_id: item.id, round: round_number, item: item,
            status: :corrected, comparison_kind: :value_correction,
            summary: summary, notes: format_notes + zero_notes(jia, yi),
            jia_location: jia_location, yi_locations: yi_locations, revision_actions: actions
          )
        else
          Finding.new(
            record_id: item.id, round: round_number, item: item,
            status: :type_mismatch, comparison_kind: :type_mismatch,
            summary: "字段 #{item.field} 前后类型不可直接比较：甲 #{jia.semantic_label}=#{jia.display_value}，" \
                     "乙 #{yi.semantic_label}=#{yi.display_value}，按格地址与类型另行核对",
            notes: format_notes, jia_location: jia_location, yi_locations: yi_locations,
            revision_actions: actions
          )
        end
      end

      def format_comparison(item, jia_location, yi_location, actions, round_number, all_yi_locations = nil)
        yi_locations = all_yi_locations || [yi_location].compact
        jia = jia_location&.evidence
        yi = yi_location&.evidence
        jia_fmt = format_signature(jia)
        yi_fmt = format_signature(yi)

        if jia_fmt == yi_fmt
          return Finding.new(
            record_id: item.id, round: round_number, item: item,
            status: :unchanged, comparison_kind: :format_equal,
            summary: "空格格式两版一致（#{yi&.format_code || 'General'}），无值变动",
            jia_location: jia_location, yi_locations: yi_locations,
            revision_actions: actions
          )
        end

        notes = []
        if yi && (yi.value_kind == :empty || yi.value_kind == :absent) && DATE_KINDS.include?(yi.style_kind)
          notes << "乙册 #{address_of(yi)} 为空格但保留日期类格式 fmt#{yi.num_fmt_id}（#{yi.format_code}）；" \
                   '空值不经过日期换算，该格式变动可核查但不虚构日期'
        end
        notes << "甲格式签名 fmt#{jia&.num_fmt_id || 0}(#{jia&.format_code || 'General/默认'})；" \
                 "乙格式签名 fmt#{yi&.num_fmt_id || 0}(#{yi&.format_code || 'General/默认'})"

        Finding.new(
          record_id: item.id, round: round_number, item: item,
          status: :format_only, comparison_kind: :format_change_on_empty,
          summary: "空格 #{address_of(yi)} 仅存在非默认格式变动（甲 #{jia&.format_code || '默认'} → " \
                   "乙 #{yi&.format_code || '默认'}），无可核实的值变更",
          notes: notes, jia_location: jia_location, yi_locations: yi_locations,
          revision_actions: actions
        )
      end

      def missing_incoming(item, jia_location, yi_location, actions, round_number, all_yi_locations = nil)
        yi_locations = all_yi_locations || [yi_location].compact
        jia = jia_location&.evidence
        yi = yi_location&.evidence
        address = address_of(yi) || item.yi_cell || '待定位'
        Finding.new(
          record_id: item.id, round: round_number, item: item,
          status: :missing_incoming, comparison_kind: :incoming_value_absent,
          summary: "原表 #{address_of(jia)} 有值 #{jia&.display_value}（#{jia&.semantic_label}），" \
                   "乙册对应格 #{address} 真的没有来件值，保留原表证据并列入未确认格位",
          notes: ['不按日期变更处理；不臆造来件值'],
          jia_location: jia_location, yi_locations: yi_locations,
          revision_actions: actions
        )
      end

      def empty_presence(item, jia_location, yi_location, actions, round_number, all_yi_locations = nil)
        yi_locations = all_yi_locations || [yi_location].compact
        jia = jia_location&.evidence
        yi = yi_location&.evidence
        if yi && EMPTY_KINDS.include?(yi.value_kind)
          return missing_incoming(item, jia_location, yi_location, actions, round_number, yi_locations)
        end

        Finding.new(
          record_id: item.id, round: round_number, item: item,
          status: :unattributed, comparison_kind: :empty_original,
          summary: "甲册 #{address_of(jia)} 为空，乙册 #{address_of(yi)} 报 #{yi&.display_value}，保留双方证据",
          jia_location: jia_location, yi_locations: yi_locations,
          revision_actions: actions
        )
      end

      def duplicate_hold(item, jia_location, yi_locations, located_yi, actions, round_number)
        descriptions = located_yi.map do |location|
          evidence = location.evidence
          "#{evidence.permanent_id}!#{evidence.cell}=#{evidence.display_value}" \
            "(#{evidence.semantic_label})"
        end
        Finding.new(
          record_id: item.id, round: round_number, item: item,
          status: :hold_duplicate, comparison_kind: :duplicate_order_conflict,
          summary: "乙册有 #{located_yi.size} 个实际工作表位置重复原单号 #{item.order_no} 且箱数不一致：" \
                   "#{descriptions.join('；')}。列实际两处并暂缓该行，其余行照常发布",
          notes: [
            '按发件登记永久编号归属，其他永久编号下的同号不合并',
            '找不到唯一归属时保留各原表证据，等待签收撤销或补证'
          ],
          jia_location: jia_location, yi_locations: yi_locations,
          revision_actions: actions
        ).tap { |finding| finding.duplicate_order = true }
      end

      def pending_inaccessible(item, jia_location, yi_locations, actions, round_number)
        target = yi_locations.map(&:evidence).find { |evidence| evidence && evidence.value_kind == :inaccessible }
        target ||= jia_location&.evidence if jia_location&.evidence&.value_kind == :inaccessible
        permanent_id = target&.permanent_id || '未知'
        part = target&.sheet_part || '已登记部件'
        Finding.new(
          record_id: item.id, round: round_number, item: item,
          status: :pending_inaccessible, comparison_kind: :sheet_inaccessible,
          summary: "已登记工作表 #{permanent_id}（#{part}）本轮不可访问且未被撤销，#{item.order_no}/#{item.field} 继续待核",
          notes: ['只要求已登记工作表可访问；不重取整本源卷'],
          jia_location: jia_location, yi_locations: yi_locations,
          revision_actions: actions
        )
      end

      def unattributed(item, jia_location, yi_locations, actions, round_number, summary)
        Finding.new(
          record_id: item.id, round: round_number, item: item,
          status: :unattributed, comparison_kind: :unique_attribution_missing,
          summary: summary, notes: ['保留原表证据，列入未确认格位'],
          jia_location: jia_location, yi_locations: yi_locations,
          revision_actions: actions
        )
      end

      def collect_revision_actions(yi_set)
        yi_set.locations.select(&:revoked).map do |location|
          evidence = location.evidence
          {
            type: :revoke_sheet_occurrence,
            signoff_id: location.origin&.dig(:signoff_id),
            permanent_id: evidence&.permanent_id,
            sheet_name: evidence&.sheet_name,
            cell: evidence&.cell,
            detail: "签收记录撤销工作表永久编号 #{evidence&.permanent_id}，该重复位置不计入本轮有效归属"
          }
        end
      end

      def duplicate_values_conflict?(locations)
        keys = locations.map { |location| location.evidence.semantic_key }
        keys.uniq.size > 1
      end

      def all_locations_inaccessible?(set)
        set.locations.any? && set.locations.all? { |location| location.evidence&.value_kind == :inaccessible }
      end

      def same_semantic?(jia, yi, jia_key, yi_key)
        return false unless jia_key[0] == yi_key[0]

        if jia_key[0] == :number
          numeric_equal?(jia_key[1], yi_key[1])
        else
          jia_key[1] == yi_key[1]
        end
      end

      def numeric_equal?(left, right)
        left = left.to_f
        right = right.to_f
        return true if left == right

        (left - right).abs <= 1e-9 * [left.abs, right.abs].max
      end

      def compatible_kinds?(jia, yi)
        return true if jia.value_kind == yi.value_kind
        return true if jia.value_kind == :number && yi.value_kind == :number

        DATE_KINDS.include?(jia.value_kind) && DATE_KINDS.include?(yi.value_kind)
      end

      def date_identity?(evidences)
        evidences.all? { |evidence| DATE_KINDS.include?(evidence.value_kind) }
      end

      def date_identity_summary(item, jia, yi)
        offset_note =
          if jia.date_system != yi.date_system
            "甲沿 #{jia.date_system} 系统：序号 #{jia.raw_value} + 格式 fmt#{jia.num_fmt_id}" \
              "(#{jia.format_code})；乙沿 #{yi.date_system} 系统：序号 #{yi.raw_value} + " \
              "格式 fmt#{yi.num_fmt_id}(#{yi.format_code})。两序号按各自纪元归一为同一日 " \
              "#{jia.display_value}，跨系统同日视为未改（两纪元相差 1462 天）"
          else
            "日期序号语义一致：#{jia.display_value}"
          end
        "字段 #{item.field} 日期保持一致：#{offset_note}"
      end

      def correction_summary(item, jia, yi)
        if item.field_key.to_s == 'cartons' || item.field =~ /箱数|数量|箱/
          "箱数按数量另行核对（不按日期换算）：甲 #{address_of(jia)} 普通数值 #{jia.display_value}" \
            "（原始 #{jia.raw_value}，#{jia.format_code || 'General'}）→ 乙 #{address_of(yi)} 普通数值 " \
            "#{yi.display_value}（原始 #{yi.raw_value}，#{yi.format_code || 'General'}），显示真实更正"
        else
          "字段 #{item.field} 真实值更正：甲 #{address_of(jia)}=#{jia.display_value}" \
            "（#{jia.semantic_label}）→ 乙 #{address_of(yi)}=#{yi.display_value}（#{yi.semantic_label}）"
        end
      end

      def zero_notes(jia, yi)
        notes = []
        notes << '乙侧值为显式零（<v>0</v>），重开不得变成空白' if yi.zero_value || yi.display_value == '0'
        notes << '甲侧 1462 是普通箱数，与日期序号 1462 仅数字巧合' if jia.raw_value.to_s == '1462' && jia.value_kind == :number
        notes
      end

      def format_difference_notes(jia, yi)
        notes = []
        if format_signature(jia) != format_signature(yi)
          notes << "格式可核查差异：甲 fmt#{jia.num_fmt_id}(#{jia.format_code}) / " \
                   "乙 fmt#{yi.num_fmt_id}(#{yi.format_code})"
        end
        notes
      end

      def format_signature(evidence)
        return [:default] if evidence.nil?

        [evidence.num_fmt_id || 0, evidence.format_code]
      end

      def address_of(evidence)
        return nil unless evidence
        return "#{evidence.permanent_id}/#{evidence.cell}" if evidence.permanent_id && evidence.cell

        evidence.cell
      end

      def evidence_note(evidence)
        evidence ? "#{evidence.permanent_id}!#{evidence.cell} = #{evidence.display_value}" : '无证据'
      end
    end
  end
end
