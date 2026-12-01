# frozen_string_literal: true

module BSON
  class Decimal128
    class ColumnAcceptance

      # The result of checking a batch of rows against one column.
      #
      # The report keeps every row, including rejected values and special
      # values. Totals include only accepted finite rows; NaN and infinity are
      # counted separately and never treated as zero.
      #
      # @since 5.2.0
      class Report
        include Enumerable

        # The checker used for this report.
        #
        # @return [ ColumnAcceptance ]
        attr_reader :checker

        # Every checked row, in input order.
        #
        # @return [ Array<Row> ]
        attr_reader :rows

        # @param [ ColumnAcceptance ] checker The column definition.
        # @param [ Array<Row> ] rows The checked rows.
        def initialize(checker, rows)
          @checker = checker
          @rows = rows.freeze
        end

        # Iterate over every row.
        #
        # @yield [Row]
        #
        # @return [ Enumerator, Array<Row> ]
        def each(&block)
          return rows.each unless block
          rows.each(&block)
        end

        # The column name, when supplied.
        #
        # @return [ String, nil ]
        def name
          checker.name
        end

        # The target integer digits.
        #
        # @return [ Integer ]
        def integer_digits
          checker.integer_digits
        end

        # The target decimal digits.
        #
        # @return [ Integer ]
        def decimal_digits
          checker.decimal_digits
        end
        alias scale decimal_digits

        # Accepted rows.
        #
        # @return [ Array<Row> ]
        def accepted
          @accepted ||= rows.select(&:accepted?)
        end

        # Finite rows that were rejected.
        #
        # @return [ Array<Row> ]
        def rejected
          @rejected ||= rows.select(&:rejected?)
        end

        # NaN and infinity rows.
        #
        # @return [ Array<Row> ]
        def special
          @special ||= rows.select(&:special?)
        end

        # NaN rows.
        #
        # @return [ Array<Row> ]
        def nan_rows
          @nan_rows ||= rows.select(&:nan?)
        end

        # Infinity rows.
        #
        # @return [ Array<Row> ]
        def infinity_rows
          @infinity_rows ||= rows.select(&:infinity?)
        end

        # Accepted rows with a negative zero sign.
        #
        # @return [ Array<Row> ]
        def negative_zero_rows
          @negative_zero_rows ||= rows.select(&:negative_zero?)
        end

        # Rows rejected because the integer part is too large.
        #
        # @return [ Array<Row> ]
        def integer_overflow_rows
          @integer_overflow_rows ||= rows.select do |row|
            row.reason_codes.include?(:integer_overflow)
          end
        end
        alias overflow_rows integer_overflow_rows

        # Rows rejected because of nonzero digits below the target scale.
        #
        # @return [ Array<Row> ]
        def nonzero_remainder_rows
          @nonzero_remainder_rows ||= rows.select do |row|
            row.reason_codes.include?(:nonzero_remainder)
          end
        end
        alias remainder_rows nonzero_remainder_rows

        # Sum of accepted values as signed integers at the target scale.
        #
        # @return [ Integer ]
        def total_scaled
          @total_scaled ||= accepted.sum(0, &:scaled_integer)
        end
        alias scaled_total total_scaled
        alias total_integer total_scaled

        # Sum of accepted values rendered at the target scale.
        #
        # @return [ String ]
        def total
          self.class.format_scaled(total_scaled, decimal_digits)
        end
        alias accepted_total total

        # Whether there are no rejected finite rows.
        #
        # Special values do not make a report fail; use #all_rows_accepted?
        # to require every row to be accepted.
        #
        # @return [ true, false ]
        def ok?
          rejected.empty?
        end

        # Whether every row, including specials, was accepted.
        #
        # @return [ true, false ]
        def all_rows_accepted?
          rejected.empty? && special.empty?
        end

        # Counts by outcome.
        #
        # @return [ Hash ]
        def counts
          {
            total: rows.length,
            accepted: accepted.length,
            rejected: rejected.length,
            integer_overflow: integer_overflow_rows.length,
            nonzero_remainder: nonzero_remainder_rows.length,
            special: special.length,
            nan: nan_rows.length,
            infinity: infinity_rows.length,
            negative_zero: negative_zero_rows.length
          }
        end

        # A summary that does not merge special values into the normal total.
        #
        # @return [ Hash ]
        def summary
          {
            column: {
              name: name,
              integer_digits: integer_digits,
              decimal_digits: decimal_digits
            },
            counts: counts,
            total_scaled: total_scaled,
            total: total,
            special: {
              present: !special.empty?,
              excluded_from_total: special.length,
              nan: nan_rows.map { |row| row.to_h },
              infinity: infinity_rows.map { |row| row.to_h }
            }
          }
        end

        # All rows as hashes.
        #
        # @return [ Array<Hash> ]
        def to_a
          rows.map(&:to_h)
        end

        # The report as a hash.
        #
        # @return [ Hash ]
        def to_h
          summary.merge(rows: to_a)
        end
        alias as_json to_h

        # Find the row for a voucher label.
        #
        # @param [ Object ] label The label supplied for the row.
        #
        # @return [ Row, nil ]
        def find_row(label)
          rows.find { |row| row.label == label }
        end
        alias [] find_row

        # Map labels to the original Decimal128 payload hex.
        #
        # @return [ Hash ]
        def source_map
          rows.each_with_object({}) do |row, map|
            map[row.label] = row.raw_hex
          end
        end

        # Group rows by exact original payload.
        #
        # @return [ Hash{String => Array<Row>} ]
        def by_source
          rows.group_by(&:raw_hex)
        end

        # Groups of values that are numerically equal at different scales.
        #
        # @return [ Array<Array<Row>> ]
        def same_value_different_scales
          groups = {}
          rows.select(&:finite?).each do |row|
            key = [ normalize_coefficient(row), row.sign ]
            (groups[key] ||= []) << row
          end
          groups.values.select do |matches|
            matches.map(&:raw_hex).uniq.length > 1
          end
        end
        alias equivalent_values same_value_different_scales

        # Same numeric value but different original payloads.
        #
        # @return [ Array<Array<Row>> ]
        def same_value_different_sources
          same_value_different_scales.reject do |matches|
            matches.map(&:exponent).uniq.length == 1
          end
        end

        # Raise a detailed error when finite rows were rejected.
        #
        # @raise [ BSON::Error::ColumnRejected ]
        #
        # @return [ self ]
        def raise_on_rejection!
          return self if rejected.empty?

          raise Error::ColumnRejected.new(self)
        end

        # Render a compact text checklist.
        #
        # @return [ String ]
        def to_s
          lines = [ "column=#{name || 'unnamed'} integer_digits=#{integer_digits} " \
                    "decimal_digits=#{decimal_digits}" ]
          rows.each do |row|
            lines << format_row(row)
          end
          lines << "total=#{total} accepted=#{accepted.length} " \
                   "rejected=#{rejected.length} special=#{special.length}"
          lines.join("\n")
        end

        # Format a scaled integer at a fixed scale.
        #
        # @param [ Integer ] integer The signed scaled integer.
        # @param [ Integer ] scale The number of decimal digits.
        #
        # @return [ String ]
        def self.format_scaled(integer, scale)
          Row.format_scaled(integer, scale)
        end

        private

        def normalize_coefficient(row)
          coefficient = row.coefficient
          exponent = row.exponent
          return [ 0, 0 ] if coefficient.zero?

          while (coefficient % 10).zero?
            coefficient /= 10
            exponent += 1
          end
          [ coefficient, exponent ]
        end

        def format_row(row)
          label = row.label.nil? ? "##{row.index}" : row.label.to_s
          detail = if row.accepted?
            "scaled=#{row.scaled_integer} stored=#{row.stored_value} " \
              "declared=#{row.declared_decimal_digits} exp=#{row.exponent} " \
              "zero_sign=#{row.zero_sign || '-'}"
          else
            "reason=#{row.reason_code}: #{row.reason}"
          end
          "#{label} #{row.status} #{detail} raw=#{row.raw_hex}"
        end
      end
    end
  end
end
