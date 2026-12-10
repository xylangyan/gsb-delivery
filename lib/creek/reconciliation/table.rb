# frozen_string_literal: true

require 'json'
require 'fileutils'

module Creek
  module Reconciliation
    # A small header-keyed table used for the dispatch register, change orders
    # and sign-off records. Supports CSV/TSV (RFC 4180 subset with quoted
    # fields), JSON arrays/objects and XLSX workbooks read through Creek.
    class Table
      attr_reader :headers, :rows, :source_path

      def initialize(headers, rows, source_path = nil)
        @headers = headers
        @rows = rows
        @source_path = source_path
      end

      def each_row
        return enum_for(:each_row) unless block_given?

        @rows.each { |row| yield row }
      end

      def self.load(path)
        expanded = File.expand_path(path)
        unless File.file?(expanded)
          raise ArgumentError, "登记表不存在: #{path}"
        end

        case File.extname(expanded).downcase
        when '.json' then from_json_file(expanded)
        when '.xlsx', '.xlsm' then from_xlsx(expanded)
        else from_delimited(expanded)
        end
      end

      def self.from_json_file(path)
        data = JSON.parse(read_text(path).delete_prefix("﻿"))
        records =
          case data
          when Array then data
          when Hash
            data['rows'] || data['entries'] || data['records'] || data['items'] || [data]
          else
            raise ArgumentError, "无法识别的 JSON 登记表结构: #{path}"
          end
        records = records.map { |record| stringify_hash(record) }
        headers = records.flat_map(&:keys).uniq
        new(headers, records, path)
      end

      def self.from_xlsx(path)
        book = Creek::Book.new(path, with_headers: true)
        sheet = book.sheets.first
        rows = []
        headers = []
        sheet.simple_rows.each do |row|
          record = {}
          row.each do |key, value|
            next if key.nil?
            header = key.to_s
            headers << header unless headers.include?(header)
            record[header] = value.nil? ? nil : value.to_s
          end
          rows << record unless record.empty?
        end
        book.close
        new(headers, rows, path)
      rescue StandardError => e
        raise ArgumentError, "无法通过 Creek 读取登记表 #{path}: #{e.message}"
      end

      def self.from_delimited(path)
        content = read_text(path)
        content = content.delete_prefix("﻿")
        delimiter = File.extname(path).downcase == '.tsv' ? "\t" : ','
        matrix = parse_delimited(content, delimiter)
        return new([], [], path) if matrix.empty?

        headers = matrix.first.map { |header| header.to_s.strip }
        rows = matrix.drop(1).filter_map do |cells|
          next if cells.all? { |cell| cell.to_s.strip.empty? }

          record = {}
          headers.each_with_index do |header, index|
            record[header] = cells[index].to_s
          end
          record
        end
        new(headers, rows, path)
      end

      # Warehouse registers may arrive as UTF-8 (with or without BOM) or as
      # legacy GBK/GB18030 text; normalize to UTF-8 before header matching.
      def self.read_text(path)
        raw = File.binread(path)
        return raw.force_encoding(Encoding::UTF_8) if raw.valid_encoding? && raw.dup.force_encoding(Encoding::UTF_8).valid_encoding?

        begin
          Encoding::Converter.new('GB18030', 'UTF-8').convert(raw)
        rescue Encoding::UndefinedConversionError, ArgumentError
          raw.force_encoding(Encoding::UTF_8)
        end
      end

      # Minimal RFC 4180 parser: quoted fields, doubled quotes, CRLF/LF.
      def self.parse_delimited(content, delimiter)
        rows = []
        row = []
        field = +''
        in_quotes = false
        index = 0

        while index < content.length
          char = content[index]
          if in_quotes
            if char == '"'
              if content[index + 1] == '"'
                field << '"'
                index += 2
                next
              end
              in_quotes = false
              index += 1
              next
            end
            field << char
            index += 1
            next
          end

          case char
          when '"'
            in_quotes = true
            index += 1
          when delimiter
            row << field
            field = +''
            index += 1
          when "\r"
            row << field
            rows << row
            row = []
            field = +''
            index += 1
            index += 1 if content[index] == "\n"
          when "\n"
            row << field
            rows << row
            row = []
            field = +''
            index += 1
          else
            field << char
            index += 1
          end
        end

        if !field.empty? || !row.empty?
          row << field
          rows << row
        end
        rows
      end

      def self.stringify_hash(hash)
        hash.each_with_object({}) do |(key, value), acc|
          acc[key.to_s] = case value
                          when nil then nil
                          when true then 'true'
                          when false then 'false'
                          when Hash, Array then JSON.generate(value)
                          else value.to_s
                          end
        end
      end
    end
  end
end
