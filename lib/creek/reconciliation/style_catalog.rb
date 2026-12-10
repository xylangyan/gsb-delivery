# frozen_string_literal: true

require 'nokogiri'

module Creek
  module Reconciliation
    # Resolves a cell's style index to its number format id, format code and
    # semantic kind. Creek already maps the built-in numFmt ids to casting
    # symbols; this catalog additionally keeps the raw numFmtId/formatCode so
    # the volume can show verifiable format evidence (including a non-default
    # format left on an otherwise empty cell).
    class StyleCatalog
      BUILTIN_FORMATS = {
        0 => 'General',
        1 => '0',
        2 => '0.00',
        3 => '#,##0',
        4 => '#,##0.00',
        9 => '0%',
        10 => '0.00%',
        11 => '0.00E+00',
        14 => 'm/d/yyyy',
        15 => 'd-mmm-yy',
        16 => 'd-mmm',
        17 => 'mmm-yy',
        18 => 'h:mm AM/PM',
        19 => 'h:mm:ss AM/PM',
        20 => 'h:mm',
        21 => 'h:mm:ss',
        22 => 'm/d/yyyy h:mm',
        37 => '#,##0 ;(#,##0)',
        38 => '#,##0 ;[Red](#,##0)',
        45 => 'mm:ss',
        46 => '[h]:mm:ss',
        47 => 'mmss.0',
        48 => '##0.0E+0',
        49 => '@'
      }.freeze

      def initialize(book)
        @book = book
        @kinds = book.style_types
        @num_fmt_ids = []
        @format_codes = {}
        parse_styles
      end

      def describe(style_index)
        index = style_index.nil? ? 0 : style_index.to_i
        num_fmt_id = @num_fmt_ids[index] || 0
        format_code = @format_codes[num_fmt_id] || BUILTIN_FORMATS[num_fmt_id]
        kind = @kinds[index]
        {
          index: index,
          num_fmt_id: num_fmt_id,
          format_code: format_code,
          kind: kind.nil? ? nil : kind.to_sym
        }
      end

      private

      def parse_styles
        styles = Creek::Styles.new(@book)
        doc = styles.styles_xml
        return unless doc

        doc.css('styleSheet numFmts numFmt').each do |num_fmt|
          @format_codes[num_fmt['numFmtId'].to_i] = num_fmt['formatCode'].to_s
        end
        doc.css('styleSheet cellXfs xf').each do |xf|
          @num_fmt_ids << (xf['numFmtId'] ? xf['numFmtId'].to_i : 0)
        end
      rescue StandardError
        @num_fmt_ids = []
      end
    end
  end
end
