# frozen_string_literal: true

require 'date'

module Creek
  module Reconciliation
    # Builds CellEvidence from a raw streaming record, resolving shared strings,
    # styles and the workbook date system. The XML default cell type is numeric
    # (t omitted); only explicit t="s"/"b"/"str"/"inlineStr" change that.
    class EvidenceBuilder
      DATE_KINDS = %i[date time date_time].freeze

      def initialize(source_book)
        @source_book = source_book
        @book = source_book.book
        @catalog = source_book.style_catalog
      end

      def build(raw, identity)
        style = @catalog.describe(raw.style_index)
        role = identity[:role]
        common = identity.merge(
          style_index: raw.style_index,
          num_fmt_id: style[:num_fmt_id],
          format_code: style[:format_code],
          style_kind: style[:kind]
        )

        if raw.value_present?
          build_valued(raw, style, common)
        else
          build_style_only(raw, style, common)
        end
      end

      private

      def build_valued(raw, style, common)
        xml_type = raw.type
        semantic_value, value_kind = cast(raw, xml_type, style[:kind])
        zero = numeric_zero?(value_kind, semantic_value, raw)

        CellEvidence.new(common.merge(
          raw_type: xml_type,
          raw_value: raw.raw_value,
          has_value: true,
          value: semantic_value,
          value_kind: value_kind,
          zero_value: zero
        ))
      end

      def build_style_only(raw, style, common)
        CellEvidence.new(common.merge(
          raw_type: raw.type,
          raw_value: nil,
          has_value: false,
          value: nil,
          value_kind: :empty,
          note: style[:kind] && DATE_KINDS.include?(style[:kind]) ? '空格仅保留日期类非默认格式，不生成日期值' : '空格仅保留非默认格式'
        ))
      end

      def cast(raw, xml_type, style_kind)
        case xml_type
        when 's'
          text = shared_string(raw.raw_value)
          [text, :text]
        when 'inlineStr'
          [raw.inline_text.to_s, :text]
        when 'str'
          [raw.raw_value.to_s, :text]
        when 'b'
          [raw.raw_value.to_i == 1, :boolean]
        when nil, 'n'
          cast_numeric(raw, style_kind)
        else
          [raw.raw_value.to_s, :text]
        end
      end

      def cast_numeric(raw, style_kind)
        text = raw.raw_value.to_s
        if DATE_KINDS.include?(style_kind)
          cast_date_like(text, style_kind)
        elsif integer_literal?(text)
          [text.to_i, :number]
        else
          [text.to_f, :number]
        end
      rescue StandardError
        [text, :text]
      end

      def cast_date_like(text, style_kind)
        casted = Creek::Styles::Converter.call(
          text, 'n', style_kind,
          shared_strings: @book.shared_strings.dictionary,
          base_date: @book.base_date
        )
        kind = style_kind == :date ? :date : style_kind == :time ? :time : :datetime
        [casted, kind]
      end

      def shared_string(index)
        dictionary = @book.shared_strings.dictionary
        return nil if dictionary.nil?

        dictionary[index.to_i].to_s
      end

      def integer_literal?(text)
        /\A-?\d+\z/.match?(text)
      end

      def numeric_zero?(kind, value, raw)
        return true if kind == :number && value == 0
        return true if %i[date time datetime].include?(kind) && integer_literal?(raw.raw_value.to_s) && raw.raw_value.to_i.zero?

        false
      end
    end
  end
end
