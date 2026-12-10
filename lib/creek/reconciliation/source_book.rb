# frozen_string_literal: true

module Creek
  module Reconciliation
    # Wraps one archive (甲册 1900 or 乙册 1904) with identity resolution and
    # registered-sheet scanning. Only worksheets named by the dispatch register
    # are opened as streams; a missing part is reported as inaccessible rather
    # than aborting the round.
    class SourceBook
      attr_reader :role, :path, :label, :book, :date_system, :open_error, :style_catalog

      def initialize(role:, path:, label: nil)
        @role = role.to_sym
        @path = File.expand_path(path)
        @label = label || role.to_s
        @date_system = 1900
        @book = nil
        @open_error = nil
        open_book
      end

      def available?
        !@book.nil?
      end

      def date_system_name
        @date_system == 1904 ? '1904' : '1900'
      end

      def physical_sheets
        return [] unless available?

        @book.sheets
      rescue StandardError => e
        @open_error = e.message
        []
      end

      # Finds the physical worksheet carrying a registered permanent number.
      # The OOXML sheetId is the stable permanent identity across reordering and
      # renaming; the register sheet name is a secondary hint.
      def sheet_for_permanent_id(permanent_id, registered_name: nil)
        wanted = permanent_id.to_s.strip
        sheets = physical_sheets

        match = sheets.find { |sheet| sheet.sheetid.to_s == wanted }
        match ||= sheets.find { |sheet| sheet.sheetid.to_s == wanted.to_i.to_s } if wanted.match?(/\A\d+\z/)
        match ||= sheets.find { |sheet| sheet.name.to_s.strip == registered_name.to_s.strip } if registered_name && !registered_name.to_s.strip.empty?
        match
      end

      def part_accessible?(sheet)
        return false unless available? && sheet

        RawSheetReader.new(@book, sheet.sheetfile).part_exists?
      end

      def scan(sheet, wanted_orders, permanent_id: nil)
        SheetScanner.new(self).scan(sheet, wanted_orders, permanent_id: permanent_id)
      end

      def close
        @book&.close
      rescue StandardError
        nil
      end

      def to_h
        {
          role: @role,
          label: @label,
          path: @path,
          exists: File.file?(@path),
          available: available?,
          date_system: @date_system,
          open_error: @open_error,
          sheet_count: physical_sheets.size
        }
      end

      private

      def open_book
        unless File.file?(@path)
          @open_error = "源卷文件不存在: #{@path}"
          return
        end
        @book = Creek::Book.new(@path)
        @date_system = @book.base_date == Creek::Book::DATE_1904 ? 1904 : 1900
        @style_catalog = StyleCatalog.new(@book)
      rescue StandardError => e
        @book = nil
        @open_error = "#{e.class}: #{e.message}"
      end
    end
  end
end
