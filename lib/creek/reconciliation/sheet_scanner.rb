# frozen_string_literal: true

require 'nokogiri'
require 'set'

module Creek
  module Reconciliation
    # One raw <c> record emitted by the streaming reader.
    RawCell = Struct.new(:ref, :row, :column, :type, :style_index, :raw_value, :inline_text, :self_closing, keyword_init: true) do
      def value_present?
        !raw_value.nil? || !inline_text.to_s.empty?
      end
    end

    # Streams a single worksheet XML part without building a DOM or padding
    # empty columns, so a volume with hundreds of thousands of sparse cells
    # only costs one SAX pass over the registered sheet.
    class RawSheetReader
      SPREADSHEETML_URI = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
      OPENER = Nokogiri::XML::Reader::TYPE_ELEMENT
      CLOSER = Nokogiri::XML::Reader::TYPE_END_ELEMENT

      def initialize(book, sheet_part)
        @book = book
        @sheet_part = normalize_part(sheet_part)
      end

      attr_reader :sheet_part

      def part_exists?
        @book.files.file.exist?(@sheet_part)
      rescue StandardError
        false
      end

      def each_cell
        return enum_for(:each_cell) unless block_given?
        return unless part_exists?

        prefix = ''
        current = nil
        @book.files.file.open(@sheet_part) do |xml|
          Nokogiri::XML::Reader.from_io(xml).each do |node|
            prefix = detect_prefix(node, prefix)
            name_c = "#{prefix}c"
            name_v = "#{prefix}v"
            name_t = "#{prefix}t"

            if node.name == name_c && node.node_type == OPENER
              current = start_cell(node)
              if node.self_closing?
                yield current
                current = nil
              end
            elsif node.name == name_c && node.node_type == CLOSER && current
              yield current
              current = nil
            elsif current && node.node_type == OPENER && (node.name == name_v || node.name == name_t)
              read_value(node, current, node.name == name_t)
            end
          end
        end
      end

      private

      def normalize_part(part)
        part = part.to_s
        return part if part.start_with?('/xl/') || part.start_with?('xl/')

        "xl/#{part}"
      end

      def detect_prefix(node, current_prefix)
        return current_prefix unless current_prefix.empty? && node.namespaces.any?

        namespace = node.namespaces.detect { |_key, uri| uri == SPREADSHEETML_URI }
        return '' unless namespace

        namespace[0].start_with?('xmlns:') ? "#{namespace[0].delete_prefix('xmlns:')}:" : ''
      end

      def start_cell(node)
        attributes = node.attributes
        ref = attributes['r'].to_s
        column, row = CellRef.split(ref)
        style = attributes['s']
        RawCell.new(
          ref: ref,
          row: row,
          column: column,
          type: attributes['t'],
          style_index: style.nil? ? nil : style.to_i,
          raw_value: nil,
          inline_text: nil,
          self_closing: node.self_closing?
        )
      end

      def read_value(node, cell, is_text_node)
        node.read
        text = node.value
        if is_text_node && cell.type == 'inlineStr'
          cell.inline_text = text
        elsif !is_text_node
          cell.raw_value = text.to_s
        elsif cell.raw_value.nil?
          cell.inline_text = text
        end
      rescue StandardError
        nil
      end
    end

    # Result of scanning one registered worksheet: header column map, the
    # order-number -> row index, evidence for wanted rows and scan statistics.
    class SheetScan
      attr_reader :sheet, :readable, :header_row, :columns, :order_column,
                  :order_index, :matched_rows, :stats, :error, :permanent_id

      def initialize(sheet, readable:, permanent_id: nil, header_row: nil, columns: {},
                     order_column: nil, order_index: {}, matched_rows: {}, stats: {}, error: nil)
        @sheet = sheet
        @readable = readable
        @permanent_id = permanent_id
        @header_row = header_row
        @columns = columns
        @order_column = order_column
        @order_index = order_index
        @matched_rows = matched_rows
        @stats = stats
        @error = error
      end

      def order_row_numbers(order_no)
        @order_index[order_no.to_s.strip] || []
      end

      def field_column(field_key)
        @columns[field_key.to_sym] || @columns[field_key.to_s]
      end
    end

    class SheetScanner
      HEADER_SCAN_LIMIT = 12

      def initialize(source_book)
        @source_book = source_book
        @builder = EvidenceBuilder.new(source_book)
      end

      def scan(sheet, wanted_orders, permanent_id: nil)
        reader = RawSheetReader.new(@source_book.book, sheet.sheetfile)
        unless reader.part_exists?
          return SheetScan.new(
            sheet,
            readable: false,
            permanent_id: permanent_id,
            error: "部件缺失: #{reader.sheet_part}",
            stats: empty_stats
          )
        end

        wanted = Array(wanted_orders).map { |order| order.to_s.strip }.reject(&:empty?).to_set
        state = {
          header_row: nil,
          columns: {},
          order_column: nil,
          order_index: Hash.new { |hash, key| hash[key] = [] },
          matched_rows: {},
          stats: { cell_elements: 0, valued_cells: 0, style_only_cells: 0, rows_seen: 0 }
        }
        row_cells = {}
        current_row = nil

        reader.each_cell do |raw|
          state[:stats][:cell_elements] += 1
          state[:stats][:valued_cells] += 1 if raw.value_present?
          state[:stats][:style_only_cells] += 1 if !raw.value_present? && !raw.style_index.nil?

          row_number = raw.row
          if current_row != row_number
            finalize_row(current_row, row_cells, sheet, permanent_id, wanted, state)
            current_row = row_number
            row_cells = {}
            state[:stats][:rows_seen] += 1
          end
          row_cells[raw.column] = raw
        end
        finalize_row(current_row, row_cells, sheet, permanent_id, wanted, state)

        SheetScan.new(
          sheet,
          readable: true,
          permanent_id: permanent_id,
          header_row: state[:header_row],
          columns: state[:columns],
          order_column: state[:order_column],
          order_index: state[:order_index],
          matched_rows: state[:matched_rows],
          stats: state[:stats]
        )
      end

      private

      def finalize_row(row_number, row_cells, sheet, permanent_id, wanted, state)
        return if row_number.nil? || row_cells.empty?

        if state[:header_row].nil? && row_number <= HEADER_SCAN_LIMIT
          mapping = detect_header(row_cells)
          unless mapping.empty?
            state[:header_row] = row_number
            state[:columns].merge!(mapping[:columns])
            state[:order_column] = mapping[:order_column]
          end
        end

        header_row = state[:header_row]
        order_column = state[:order_column]
        return unless header_row && row_number > header_row && order_column

        order_text = cell_text(row_cells[order_column])
        return if order_text.nil? || order_text.to_s.strip.empty?

        key = order_text.to_s.strip
        state[:order_index][key] << row_number
        if wanted.include?(key)
          state[:matched_rows][key] ||= []
          state[:matched_rows][key] << { row: row_number, cells: build_row_evidence(row_number, row_cells, sheet, permanent_id) }
        end
      end

      def detect_header(row_cells)
        columns = {}
        order_column = nil
        row_cells.each do |column, raw|
          text = cell_text(raw)
          next if text.nil?

          canonical = Dictionary.canonical_key(text)
          field = Dictionary.canonical_field(text)
          if canonical == :order_no
            order_column ||= column
          elsif canonical && %i[permanent_id sheet_name].include?(canonical)
            columns[canonical] ||= column
          elsif field.is_a?(Symbol) && %i[date cartons time format_trace note].include?(field)
            columns[field] ||= column
          elsif field.is_a?(String) && !field.empty?
            columns[field] ||= column
          end
        end
        return {} if columns.empty? && order_column.nil?

        { columns: columns, order_column: order_column }
      end

      def cell_text(raw)
        return nil unless raw

        if raw.type == 's'
          dictionary = @source_book.book.shared_strings.dictionary
          dictionary[raw.raw_value.to_i]
        elsif raw.type == 'inlineStr'
          raw.inline_text
        else
          raw.raw_value
        end
      end

      def build_row_evidence(row_number, row_cells, sheet, permanent_id)
        row_cells.transform_values do |raw|
          @builder.build(raw, identity_for(raw, row_number, sheet, permanent_id))
        end
      end

      def identity_for(raw, row_number, sheet, permanent_id)
        column, = CellRef.split(raw.ref)
        {
          role: @source_book.role,
          source_path: @source_book.path,
          date_system: @source_book.date_system,
          permanent_id: permanent_id || sheet.sheetid.to_s,
          sheet_name: sheet.name,
          rid: sheet.rid,
          sheet_part: sheet.sheetfile,
          cell: raw.ref,
          row: row_number,
          column: column
        }
      end

      def empty_stats
        { cell_elements: 0, valued_cells: 0, style_only_cells: 0, rows_seen: 0 }
      end
    end
  end
end
