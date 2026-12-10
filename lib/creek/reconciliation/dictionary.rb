# frozen_string_literal: true

module Creek
  module Reconciliation
    # Header vocabulary shared by the register, change orders, sign-off records
    # and the inventory worksheets. Chinese warehouse headers and English
    # machine headers are accepted and normalized to canonical keys.
    module Dictionary
      module_function

      ALIASES = {
        permanent_id: %w[
          工作表永久编号 工作表永久号 工作表编号 永久编号 永久号 工作表ID
          sheetid sheet_id permanent_id permanent_sheet_id worksheet_id
        ],
        order_no: %w[
          原单号 原始单号 原单据号 原单编号 单据号 单号 订单号
          order_no original_order_no document_no order_number
        ],
        book_scope: %w[
          册别 册次 档案册 来源册 版本册 所属册 book role volume side
        ],
        sheet_name: %w[
          表名 工作表名 工作表名称 页名 sheet_name sheet_title
        ],
        item_id: %w[
          变动单号 变动单编号 变动编号 核对单号 记录ID 记录编号 项次 序号
          item_id change_id change_order_no id
        ],
        field: %w[
          核对字段 字段 核对项 项目 核对内容 field check_field attribute
        ],
        jia_cell: %w[甲格地址 甲册格地址 甲地址 甲方格地址 jia_cell jia_address],
        yi_cell: %w[乙格地址 乙册格地址 乙地址 乙方格地址 yi_cell yi_address],
        signoff_id: %w[签收记录号 签收编号 签收单号 签收号 signoff_id receipt_id],
        action: %w[动作 类型 处理动作 记录类型 action kind],
        revoke_permanent_id: %w[
          撤销永久编号 撤销工作表编号 撤销工作表永久编号 撤销重复工作表编号
          重复工作表编号 被撤销编号 被撤销工作表永久编号
          revoke_permanent_id revoked_sheet_id
        ],
        retain_order_no: %w[
          保留原单号 应保留原件编号 保留单号 保留原件编号 应保留原单号
          retain_order_no retained_order_no
        ],
        retain_permanent_id: %w[
          保留永久编号 保留工作表编号 保留工作表永久编号 应保留永久编号
          应保留工作表永久编号 retain_permanent_id retained_sheet_id
        ],
        cell: %w[可读格 补证格 格地址 单元格 地址 cell address cell_ref],
        evidence_value: %w[可读值 补证值 值 单元格值 value raw_value],
        evidence_type: %w[值类型 数据类型 类型 type value_type],
        note: %w[说明 备注 详情 原因 note reason remark details],
        source_file: %w[源文件 档案 文件 path source_file]
      }.freeze

      FIELD_ALIASES = {
        date: %w[盘点日期 日期 盘点日 清点日期 日期值 date inventory_date],
        cartons: %w[箱数 箱量 箱数箱 数量 件数 箱 普通箱数 cartons boxes box_count count quantity qty],
        time: %w[盘点钟点 钟点 盘点时间 时间 时刻 time clock_time],
        format_trace: %w[格式留痕 格式痕迹 空格格式 格式变动 格式 format format_trace]
      }.freeze

      STATUS_LABELS = {
        unchanged: '未改（跨日期系统同日）',
        corrected: '真实更正',
        format_only: '仅格式变动（空格留格式）',
        missing_incoming: '缺来件值（原表证据保留）',
        hold_duplicate: '重复归属冲突·暂缓',
        pending_inaccessible: '表暂不可访问·继续待核',
        unattributed: '归属不唯一·保留原表证据',
        revoked: '重复工作表已撤销',
        resolved_revision: '修订解除暂缓',
        supplemented: '补证确认',
        type_mismatch: '前后类型不一致·需人工核对'
      }.freeze

      def normalize_header(text)
        value = text.to_s.strip
        value = value.delete_prefix('﻿')
        value.gsub(/[\s　:：*＊]/, '')
             .gsub(/[（(].*?[）)]/, '')
             .downcase
      end

      def canonical_key(header)
        normalized = normalize_header(header)
        return nil if normalized.empty?

        ALIASES.each do |key, aliases|
          return key if aliases.any? { |alias_text| normalize_header(alias_text) == normalized }
        end
        nil
      end

      # Maps a free-form field label (e.g. "箱数" or "cartons") to a canonical
      # field key. Unknown labels are returned as their normalized text so the
      # header-based alignment still works.
      def canonical_field(label)
        normalized = normalize_header(label)
        FIELD_ALIASES.each do |key, aliases|
          return key if aliases.any? { |alias_text| normalize_header(alias_text) == normalized }
        end
        normalized.to_sym
      end

      def book_role(value)
        text = value.to_s.strip
        return :jia if %w[甲 甲册 甲方 jia a 1900 1900系统].include?(text.downcase) || text.include?('甲')
        return :yi if %w[乙 乙册 乙方 yi b 1904 1904系统].include?(text.downcase) || text.include?('乙')

        nil
      end

      def status_label(status)
        STATUS_LABELS[status.to_sym] || status.to_s
      end
    end
  end
end
