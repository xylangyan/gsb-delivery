# frozen_string_literal: true

module Creek
  module Reconciliation
    # Column-letter / row-number helpers for A1-style cell addresses.
    module CellRef
      module_function

      def split(ref)
        match = /\A\s*([A-Za-z]+)(\d+)\s*\z/.match(ref.to_s)
        return [nil, nil] unless match

        [match[1].upcase, match[2].to_i]
      end

      def normalize(ref)
        column, row = split(ref)
        return nil if column.nil?

        "#{column}#{row}"
      end

      def letters_to_index(letters)
        index = 0
        letters.to_s.upcase.each_char do |char|
          index = index * 26 + (char.ord - 64)
        end
        index
      end

      def index_to_letters(index)
        result = +''
        while index.positive?
          index, remainder = index.divmod(26)
          remainder = 26 if remainder.zero?
          result = (64 + remainder).chr + result
          index -= 1 if remainder == 26
        end
        result
      end

      def join(column, row)
        "#{column}#{row}"
      end
    end
  end
end
