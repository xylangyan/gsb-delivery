# frozen_string_literal: true

require 'date'

module Creek
  module Reconciliation
    # Immutable-ish evidence for one worksheet cell (or one expected-but-absent
    # cell position). Every comparison in the volume is backed by these facts so
    # that before/after types and values can be re-verified from the archives.
    class CellEvidence
      ATTRIBUTES = %i[
        role source_path date_system permanent_id sheet_name rid sheet_part
        cell row column exists has_value raw_type style_index num_fmt_id
        format_code style_kind raw_value value value_kind readable revoked
        supplementary note zero_value
      ].freeze

      attr_reader(*ATTRIBUTES)

      def initialize(attributes = {})
        ATTRIBUTES.each do |name|
          instance_variable_set(:"@#{name}", attributes[name])
        end
        @exists = true if @exists.nil?
        @has_value = false if @has_value.nil?
        @readable = true if @readable.nil?
        @revoked = false if @revoked.nil?
        @supplementary = false if @supplementary.nil?
        @zero_value = false if @zero_value.nil?
      end

      def self.missing(position)
        new(
          role: position[:role],
          source_path: position[:source_path],
          date_system: position[:date_system],
          permanent_id: position[:permanent_id],
          sheet_name: position[:sheet_name],
          rid: position[:rid],
          sheet_part: position[:sheet_part],
          cell: position[:cell],
          row: position[:row],
          column: position[:column],
          exists: false,
          has_value: false,
          value_kind: :missing,
          readable: position[:readable] != false,
          note: position[:note]
        )
      end

      def self.inaccessible(position)
        new(
          role: position[:role],
          source_path: position[:source_path],
          date_system: position[:date_system],
          permanent_id: position[:permanent_id],
          sheet_name: position[:sheet_name],
          rid: position[:rid],
          sheet_part: position[:sheet_part],
          cell: position[:cell],
          row: position[:row],
          column: position[:column],
          exists: false,
          has_value: false,
          value_kind: :inaccessible,
          readable: false,
          note: position[:note] || '已登记工作表部件在源卷中不可访问'
        )
      end

      def self.absent(position)
        new(
          role: position[:role],
          source_path: position[:source_path],
          date_system: position[:date_system],
          permanent_id: position[:permanent_id],
          sheet_name: position[:sheet_name],
          rid: position[:rid],
          sheet_part: position[:sheet_part],
          cell: position[:cell],
          row: position[:row],
          column: position[:column],
          exists: false,
          has_value: false,
          value_kind: :absent,
          readable: position[:readable] != false,
          note: position[:note] || '该格在工作表中不存在（默认格式）'
        )
      end

      def self.not_registered(position)
        new(
          role: position[:role],
          source_path: position[:source_path],
          date_system: position[:date_system],
          permanent_id: position[:permanent_id],
          sheet_name: position[:sheet_name],
          rid: position[:rid],
          sheet_part: position[:sheet_part],
          cell: position[:cell],
          row: position[:row],
          column: position[:column],
          exists: false,
          has_value: false,
          value_kind: :not_registered,
          readable: false,
          note: position[:note] || '该档案的发件登记中没有此单号归属'
        )
      end

      def date_value
        value.is_a?(Date) ? value : nil
      end

      def time_value
        value.is_a?(Time) ? value : nil
      end

      # Canonical comparable key. Date serials are normalized through each
      # workbook's own 1900/1904 epoch so serial 1462 (1900) and serial 0
      # (1904) collapse to the same calendar day.
      def semantic_key
        case value_kind
        when :date
          [:date, value.iso8601]
        when :datetime
          [:datetime, value.respond_to?(:iso8601) ? value.iso8601 : value.to_s]
        when :time
          seconds = (raw_value.to_f * 86_400).round
          [:time, seconds]
        when :number
          [:number, numeric_comparable]
        when :boolean
          [:boolean, value]
        when :text
          [:text, value.to_s]
        when :empty
          [:empty, nil]
        when :absent
          [:absent, nil]
        when :missing, :inaccessible, :not_registered
          [value_kind, nil]
        else
          [:raw, raw_value.to_s]
        end
      end

      def numeric_comparable
        return value if value.is_a?(Numeric)

        raw_value.to_f
      end

      def display_value
        case value_kind
        when :date then value.iso8601
        when :datetime then value.strftime('%Y-%m-%d %H:%M:%S')
        when :time then format_time(value)
        when :number then format_number(value)
        when :boolean then value ? 'TRUE' : 'FALSE'
        when :text then value.to_s
        when :empty then ''
        when :absent then '<格不存在>'
        when :missing then '<无来件值>'
        when :inaccessible then '<表不可访问>'
        when :not_registered then '<未登记归属>'
        else raw_value.to_s
        end
      end

      def type_label
        parts = []
        parts << "xml:#{raw_type}" if raw_type
        parts << "style##{style_index}" if style_index
        parts << "fmt#{num_fmt_id}" if num_fmt_id
        parts << style_kind.to_s if style_kind
        parts << value_kind.to_s
        parts.uniq.join(' / ')
      end

      # Human-readable, verifiable type description used in the receiving desk.
      def semantic_label
        format_part = num_fmt_id ? "fmt#{num_fmt_id}(#{format_code})" : 'General'
        case value_kind
        when :date then "日期·#{format_part}"
        when :time then "钟点·#{format_part}"
        when :datetime then "日期时间·#{format_part}"
        when :number then "普通数值·#{format_part}"
        when :boolean then '布尔值'
        when :text then raw_type == 's' ? '共享字符串文本' : raw_type == 'inlineStr' ? '内联文本' : '文本'
        when :empty then "空格仅样式 s##{style_index}·#{format_part}"
        when :absent then '格元素不存在（默认格式）'
        when :missing then '无来件值'
        when :inaccessible then '工作表不可访问'
        when :not_registered then '发件登记无归属'
        else type_label
        end
      end

      def to_h
        ATTRIBUTES.to_h do |name|
          [name, serialize_value(instance_variable_get(:"@#{name}"))]
        end
      end

      private

      def format_time(time)
        return '' unless time.is_a?(Time)

        format('%<h>02d:%<m>02d:%<s>02d', h: time.hour, m: time.min, s: time.sec)
      end

      def format_number(number)
        return number.to_s unless number.is_a?(Numeric)

        integer = number.to_i
        return integer.to_s if number == integer && number.abs < 1e15

        number.to_s
      end

      def serialize_value(value)
        case value
        when Date, Time then value.to_s
        when true, false, nil, Integer, Float, String then value
        else value.to_s
        end
      end
    end
  end
end
