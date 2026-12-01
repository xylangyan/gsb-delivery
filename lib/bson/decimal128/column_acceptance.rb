# frozen_string_literal: true

require "bson/decimal128"

module BSON
  class Decimal128

    # Checks Decimal128 values against a fixed-point column definition before
    # they are imported. A value is accepted only when it can be represented
    # exactly at the column's scale without truncation or rounding, and its
    # integer part fits within the column's integer digits.
    #
    # All decisions are made from the Decimal128 coefficient and exponent with
    # integer arithmetic. No binary floating point value is used.
    #
    # @example Check a batch of closing vouchers.
    #   column = BSON::Decimal128::ColumnAcceptance.new(
    #     integer_digits: 2,
    #     decimal_digits: 2
    #   )
    #   report = column.check([
    #     { label: "voucher-1", value: BSON::Decimal128.new("1.20") },
    #     { label: "voucher-2", value: BSON::Decimal128.new("1.2") }
    #   ])
    #   report.accepted_total # => "2.40"
    #   report.total_scaled   # => 240
    #
    # @since 5.2.0
    class ColumnAcceptance

      # The maximum number of digits allowed before the decimal point.
      #
      # @return [ Integer ]
      attr_reader :integer_digits

      # The fixed number of digits stored after the decimal point.
      #
      # @return [ Integer ]
      attr_reader :decimal_digits

      # An optional column name included in reports.
      #
      # @return [ String, nil ]
      attr_reader :name

      alias integer_places integer_digits
      alias integer_part_digits integer_digits
      alias decimal_places decimal_digits
      alias fraction_digits decimal_digits
      alias scale decimal_digits

      # Build a checker and immediately check a set of rows.
      #
      # @param [ Enumerable ] rows The rows to check.
      # @param [ Hash ] options The column definition.
      #
      # @return [ Report ]
      def self.check(rows, **options)
        new(**options).check(rows)
      end

      class << self
        alias verify check
        alias checklist check
      end

      # Create a column definition.
      #
      # Both positional and keyword arguments are supported. `scale` is an
      # alias for `decimal_digits`. When `precision` and `scale` are supplied,
      # the integer digits are derived as `precision - scale`.
      #
      # @param [ Integer, nil ] integer_digits Maximum integer digits.
      # @param [ Integer, nil ] decimal_digits Fixed decimal digits.
      # @param [ Hash ] options Additional column options.
      #
      # @option options [ Integer ] :integer_digits Maximum integer digits.
      # @option options [ Integer ] :integer_places Alias for integer_digits.
      # @option options [ Integer ] :max_integer_digits Alias for integer_digits.
      # @option options [ Integer ] :decimal_digits Fixed decimal digits.
      # @option options [ Integer ] :decimal_places Alias for decimal_digits.
      # @option options [ Integer ] :scale Alias for decimal_digits.
      # @option options [ Integer ] :precision Total digits (with scale).
      # @option options [ String ] :name Optional column name.
      def initialize(integer_digits = nil, decimal_digits = nil, **options)
        integer_digits = first_present(
          integer_digits,
          options[:integer_digits],
          options[:integer_places],
          options[:max_integer_digits]
        )
        decimal_digits = first_present(
          decimal_digits,
          options[:decimal_digits],
          options[:decimal_places],
          options[:scale]
        )

        if integer_digits.nil? && options[:precision] && !decimal_digits.nil?
          integer_digits = options[:precision] - decimal_digits
        end

        @integer_digits = validate_digits!(integer_digits, "integer_digits")
        @decimal_digits = validate_digits!(decimal_digits, "decimal_digits")
        @name = options[:name]
        freeze
      end

      # Check one Decimal128 value and return its row result.
      #
      # @param [ BSON::Decimal128 ] value The value to check.
      # @param [ String, nil ] label Caller supplied voucher identifier.
      # @param [ Object, nil ] voucher Caller supplied original voucher object.
      # @param [ Integer, nil ] index Position in the input batch.
      #
      # @return [ Row ]
      def accept(value, label: nil, voucher: nil, index: nil)
        unless value.is_a?(Decimal128)
          raise ArgumentError, "value must be a BSON::Decimal128"
        end
        voucher = value if voucher.nil?
        Row.new(self, value, label: label, index: index, voucher: voucher)
      end

      # Check one value supplied in any supported row form.
      #
      # @param [ BSON::Decimal128, Array, Hash ] row The row to check.
      # @param [ String, nil ] label Optional identifier when row is a value.
      # @param [ Integer, nil ] index Position in the input batch.
      #
      # @return [ Row ]
      def accept_row(row, label: nil, index: nil)
        row_label, value, raw, voucher = normalize_row(row)
        row_label = label if row_label.nil?
        if raw.nil?
          accept(value, label: row_label, voucher: voucher, index: index)
        else
          accept_raw(raw, label: row_label, voucher: voucher, index: index)
        end
      end
      alias check_row accept_row

      # Check a value supplied as its raw 16-byte Decimal128 payload.
      #
      # @param [ String, BSON::ByteBuffer ] raw_bytes The 16 byte decimal value.
      # @param [ String, nil ] label Caller supplied voucher identifier.
      # @param [ Object, nil ] voucher Caller supplied original voucher object.
      # @param [ Integer, nil ] index Position in the input batch.
      #
      # @return [ Row ]
      def accept_raw(raw_bytes, label: nil, voucher: nil, index: nil)
        raw_bytes = raw_bytes.to_s if raw_bytes.is_a?(BSON::ByteBuffer)
        voucher = raw_bytes if voucher.nil?
        Row.from_raw(self, raw_bytes, label: label, index: index,
                     voucher: voucher)
      end
      alias check_raw accept_raw

      # Check a batch of rows.
      #
      # Rows may be Decimal128 instances, `[label, value]` pairs, hashes with
      # `:label`/`:id` and `:value`/`:decimal` keys, or hashes with `:raw` or
      # `:raw_hex` for a raw Decimal128 payload. A hash of label => value pairs
      # is also accepted.
      #
      # @param [ Enumerable, Hash, BSON::Decimal128 ] rows The input rows.
      #
      # @return [ Report ]
      def check(rows)
        unless rows.is_a?(Enumerable)
          return Report.new(self, [ accept_row(rows) ])
        end

        checked = normalize_rows(rows).each_with_index.map do |entry, index|
          label, value, raw, voucher = entry
          if raw.nil?
            accept(value, label: label, voucher: voucher, index: index)
          else
            accept_raw(raw, label: label, voucher: voucher, index: index)
          end
        end
        Report.new(self, checked)
      end
      alias call check
      alias checklist check

      # Check a batch of rows and raise when a finite row is rejected.
      #
      # @param [ Enumerable, Hash, BSON::Decimal128 ] rows The input rows.
      #
      # @raise [ BSON::Error::ColumnRejected ]
      #
      # @return [ Report ]
      def check!(rows)
        check(rows).raise_on_rejection!
      end

      private

      def first_present(*values)
        values.find { |value| !value.nil? }
      end

      def validate_digits!(value, name)
        unless value.is_a?(Integer) && value >= 0
          raise ArgumentError, "#{name} must be a non-negative Integer"
        end
        value
      end

      def normalize_rows(rows)
        return [ normalize_row(rows) ] if single_row_hash?(rows)
        if rows.is_a?(Hash)
          return rows.map { |label, value| [ label, value, nil, nil ] }
        end

        rows.to_a.map { |row| normalize_row(row) }
      end

      def single_row_hash?(row)
        return false unless row.is_a?(Hash)
        return false if row.values.all? { |value| value.is_a?(Decimal128) }

        keys = row.keys.map(&:to_sym)
        descriptor_keys = %i[
          value decimal decimal128 bson raw raw_bytes bytes raw_hex hex
        ]
        label_keys = %i[ label id name key voucher source ]
        return true if keys.any? { |key| descriptor_keys.include?(key) }

        keys.length <= 2 && keys.any? { |key| label_keys.include?(key) }
      end

      def normalize_row(row)
        case row
        when Row
          [ row.label, row.value, row.raw_bytes, row.voucher ]
        when Decimal128
          [ nil, row, nil, nil ]
        when String
          [ nil, nil, row, nil ]
        when BSON::ByteBuffer
          [ nil, nil, row.to_s, row ]
        when Array
          normalize_array_row(row)
        when Hash
          normalize_hash_row(row)
        else
          raise ArgumentError,
                "a row must be a BSON::Decimal128, raw bytes, a 2 element " \
                "Array, or a Hash"
        end
      end

      def normalize_array_row(row)
        unless row.length == 2 || row.length == 3 || row.length == 4
          raise ArgumentError,
                "a row array must be [label, value], [label, value, raw], " \
                "or [label, value, raw, voucher]"
        end
        [ row[0], row[1], row[2], row[3] ]
      end

      def normalize_hash_row(row)
        label = fetch_key(row, :label, :id, :name, :key)
        raw = fetch_key(row, :raw, :raw_bytes, :bytes)
        if raw.nil?
          hex = fetch_key(row, :raw_hex, :hex)
          raw = [ hex ].pack("H*") if hex
        end
        value = fetch_key(row, :value, :decimal, :decimal128, :bson)
        if value.nil? && raw.nil?
          raise ArgumentError, "a row hash must contain a value or raw payload"
        end
        [ label, value, raw, fetch_key(row, :voucher, :source) ]
      end

      def fetch_key(row, *names)
        names.each do |name|
          return row[name] if row.key?(name)
          string_name = name.to_s
          return row[string_name] if row.key?(string_name)
        end
        nil
      end
    end
  end
end

require "bson/decimal128/column_acceptance/row"
require "bson/decimal128/column_acceptance/report"
