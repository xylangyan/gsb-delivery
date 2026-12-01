# frozen_string_literal: true

module BSON
  class Decimal128
    class ColumnAcceptance

      # The result of checking one Decimal128 value against a column.
      #
      # The row keeps the original 16 byte Decimal128 payload, so the exact
      # BSON voucher that produced the result can be reconstructed and checked
      # later even when two vouchers have the same numeric value but different
      # Decimal128 representations.
      #
      # @since 5.2.0
      class Row

        # Sign bit in the high 64 bits.
        SIGN_BIT_MASK = 1 << 63

        # Mask for the two highest combination bits.
        COMBINATION_MASK = 3 << 61

        # Mask selecting the alternate finite form bits.
        ALTERNATE_FORM_MASK = 3 << 61

        # Mask for NaN values.
        NAN_MASK = 0x7c00000000000000

        # Mask for infinity values.
        INFINITY_MASK = 0x7800000000000000

        # Mask for the signaling NaN bit.
        SIGNALING_NAN_MASK = 1 << 57

        # Mask for NaN payload bits in the high word.
        NAN_PAYLOAD_MASK = 0x0003ffffffffffff

        # The checker that produced this row.
        #
        # @return [ ColumnAcceptance ]
        attr_reader :checker

        # The original Decimal128 value.
        #
        # @return [ BSON::Decimal128 ]
        attr_reader :value

        # Caller supplied voucher identifier.
        #
        # @return [ Object, nil ]
        attr_reader :label

        # Caller supplied original voucher object.
        #
        # @return [ Object, nil ]
        attr_reader :voucher

        # Position in the input batch.
        #
        # @return [ Integer, nil ]
        attr_reader :index

        # Original 16 byte Decimal128 payload.
        #
        # @return [ String ]
        attr_reader :raw_bytes
        alias origin_bytes raw_bytes
        alias payload raw_bytes

        # Original low 64 bits.
        #
        # @return [ Integer ]
        attr_reader :low

        # Original high 64 bits.
        #
        # @return [ Integer ]
        attr_reader :high

        # Value kind: :finite, :nan, or :infinity.
        #
        # @return [ Symbol ]
        attr_reader :kind

        # Value sign: :positive or :negative.
        #
        # @return [ Symbol ]
        attr_reader :sign

        # Accepted status or rejection reason.
        #
        # @return [ Symbol ]
        attr_reader :status

        # Original Decimal128 coefficient. Nil for special values.
        #
        # @return [ Integer, nil ]
        attr_reader :coefficient

        # Original Decimal128 exponent. Nil for special values.
        #
        # @return [ Integer, nil ]
        attr_reader :exponent

        # Number of decimal digits declared by the original exponent.
        #
        # For example, 1.20 has 2 and 1.2 has 1.
        #
        # @return [ Integer, nil ]
        attr_reader :declared_decimal_digits

        # The signed integer at the target scale, when accepted.
        #
        # @return [ Integer, nil ]
        attr_reader :scaled_integer

        # Number of integer digits used by the value.
        #
        # Zero when the value has no nonzero integer digits.
        #
        # @return [ Integer, nil ]
        attr_reader :integer_digits_used

        # Digits left over after applying the target scale.
        #
        # @return [ Integer, nil ]
        attr_reader :remainder

        # Number of digits beyond the target scale that were not zero.
        #
        # @return [ Integer, nil ]
        attr_reader :extra_decimal_digits

        # Reason code when the row is not accepted.
        #
        # @return [ Symbol, nil ]
        attr_reader :reason_code

        # Every applicable reason code when the row is not accepted.
        #
        # A value may exceed the integer digits and also have nonzero digits
        # below the target scale.
        #
        # @return [ Array<Symbol> ]
        attr_reader :reason_codes
        alias reasons reason_codes

        # Human readable reason when the row is not accepted.
        #
        # @return [ String, nil ]
        attr_reader :reason

        # Whether the NaN is signaling.
        #
        # @return [ true, false, nil ]
        attr_reader :signaling_nan

        # NaN payload when the value is NaN.
        #
        # @return [ Integer, nil ]
        attr_reader :nan_payload

        alias low_bits low
        alias high_bits high
        alias original_exponent exponent
        alias original_scale declared_decimal_digits
        alias source_scale declared_decimal_digits
        alias reported_decimal_digits declared_decimal_digits
        alias input_decimal_digits declared_decimal_digits
        alias integer_encoding scaled_integer
        alias signed_scaled_integer scaled_integer

        class << self
          # Build a row from raw 16 byte Decimal128 payload.
          #
          # @param [ ColumnAcceptance ] checker The column definition.
          # @param [ String ] raw_bytes The raw Decimal128 payload.
          # @param [ String, nil ] label Caller supplied identifier.
          # @param [ Object, nil ] voucher Caller supplied original voucher.
          # @param [ Integer, nil ] index Position in the input batch.
          #
          # @return [ Row ]
          def from_raw(checker, raw_bytes, label: nil, voucher: nil, index: nil)
            new(checker, nil, raw_bytes: raw_bytes, label: label,
                voucher: voucher, index: index)
          end
        end

        # Check one value.
        #
        # @param [ ColumnAcceptance ] checker The column definition.
        # @param [ BSON::Decimal128, nil ] value The value to check.
        # @param [ String, nil ] raw_bytes Raw payload when value is omitted.
        # @param [ String, nil ] label Caller supplied identifier.
        # @param [ Object, nil ] voucher Caller supplied original voucher.
        # @param [ Integer, nil ] index Position in the input batch.
        def initialize(checker, value = nil, raw_bytes: nil, label: nil,
                       voucher: nil, index: nil)
          @checker = checker
          @label = label
          @voucher = voucher
          @index = index

          if value.nil? && raw_bytes.nil?
            raise ArgumentError, "a Decimal128 value or raw payload is required"
          end
          if raw_bytes && raw_bytes.bytesize != 16
            raise ArgumentError, "a raw Decimal128 payload must be exactly 16 bytes"
          end
          if value && !value.is_a?(BSON::Decimal128)
            raise ArgumentError, "value must be a BSON::Decimal128"
          end

          @raw_bytes = raw_bytes ? raw_bytes.b : value.to_bson.to_s.b
          @raw_bytes.freeze
          @low, @high = @raw_bytes.unpack("Q<Q<")
          analyze!
        end

        # Whether the value was accepted.
        #
        # @return [ true, false ]
        def accepted?
          status == :accepted
        end

        # Whether the value is finite but was rejected.
        #
        # @return [ true, false ]
        def rejected?
          status == :integer_overflow || status == :nonzero_remainder
        end

        # Whether the value is NaN or infinity.
        #
        # @return [ true, false ]
        def special?
          kind == :nan || kind == :infinity
        end

        # Whether the value is finite.
        #
        # @return [ true, false ]
        def finite?
          kind == :finite
        end

        # Whether the value is NaN.
        #
        # @return [ true, false ]
        def nan?
          kind == :nan
        end

        # Whether the value is infinity.
        #
        # @return [ true, false ]
        def infinity?
          kind == :infinity
        end

        # Whether the value is negative.
        #
        # @return [ true, false ]
        def negative?
          sign == :negative
        end

        # Whether the value is a finite zero.
        #
        # @return [ true, false ]
        def zero?
          finite? && coefficient.zero?
        end

        # Sign of a zero value, or nil for non-zero values.
        #
        # @return [ Symbol, nil ]
        def zero_sign
          return unless zero?
          sign
        end

        # Whether the value has a negative zero sign.
        #
        # @return [ true, false ]
        def negative_zero?
          zero? && negative?
        end

        # Original payload as an uppercase or lowercase hex string.
        #
        # @param [ Symbol ] letter_case The output case, :lower or :upper.
        #
        # @return [ String ]
        def raw_hex(letter_case: :lower)
          hex = raw_bytes.unpack1("H*")
          letter_case == :upper ? hex.upcase : hex
        end
        alias hex raw_hex

        # Rebuild the exact original Decimal128 value from the stored payload.
        #
        # @return [ BSON::Decimal128 ]
        def original_value
          BSON::Decimal128.from_bson(BSON::ByteBuffer.new(raw_bytes))
        end
        alias reconstructed_value original_value
        alias source_value original_value

        # Check that the stored payload still round trips through BSON.
        #
        # @return [ true, false ]
        def source_intact?
          original_value.to_bson.to_s.b == raw_bytes
        end

        # Whether another row came from the same exact Decimal128 payload.
        #
        # @param [ Row, String ] other The other row or raw payload.
        #
        # @return [ true, false ]
        def same_source_as?(other)
          other_bytes = other.is_a?(Row) ? other.raw_bytes : other.b
          raw_bytes == other_bytes
        end

        # The accepted value rendered at the target scale.
        #
        # @return [ String, nil ]
        def stored_value
          return unless accepted?
          self.class.format_scaled(scaled_integer, checker.decimal_digits)
        end
        alias accepted_value stored_value

        # Format a signed integer at a fixed scale.
        #
        # @param [ Integer ] integer The signed scaled integer.
        # @param [ Integer ] scale The number of decimal digits.
        #
        # @return [ String ]
        def self.format_scaled(integer, scale)
          sign = integer.negative? ? "-" : ""
          digits = integer.abs.to_s
          return sign + digits if scale.zero?

          digits = digits.rjust(scale + 1, "0")
          sign + digits[0...-scale] + "." + digits[-scale..-1]
        end

        # Convert the row to a hash suitable for reports.
        #
        # @return [ Hash ]
        def to_h
          {
            label: label,
            index: index,
            status: status,
            accepted: accepted?,
            kind: kind,
            sign: sign,
            zero_sign: zero_sign,
            coefficient: coefficient,
            exponent: exponent,
            declared_decimal_digits: declared_decimal_digits,
            scaled_integer: scaled_integer,
            integer_digits_used: integer_digits_used,
            remainder: remainder,
            extra_decimal_digits: extra_decimal_digits,
            reason_code: reason_code,
            reason_codes: reason_codes,
            reason: reason,
            signaling_nan: signaling_nan,
            nan_payload: nan_payload,
            low: low,
            high: high,
            raw_hex: raw_hex,
            stored_value: stored_value
          }
        end
        alias as_json to_h

        # Render a short description of the row.
        #
        # @return [ String ]
        def inspect
          "#<#{self.class.name} label=#{label.inspect} status=#{status} value=#{value || raw_hex}>"
        end

        private

        def analyze!
          @sign = if (@high & SIGN_BIT_MASK).zero?
            :positive
          else
            :negative
          end

          unsigned_high = @high & 0x7fff_ffff_ffff_ffff

          if (unsigned_high & NAN_MASK) == NAN_MASK
            analyze_nan!(unsigned_high)
          elsif (unsigned_high & INFINITY_MASK) == INFINITY_MASK
            analyze_infinity!
          else
            analyze_finite!(unsigned_high)
          end
        end

        def analyze_nan!(unsigned_high)
          @kind = :nan
          @status = :nan
          @signaling_nan = !(unsigned_high & SIGNALING_NAN_MASK).zero?
          @nan_payload = ((unsigned_high & NAN_PAYLOAD_MASK) << 64) | @low
          @reason_code = :nan
          @reason_codes = [ :nan ]
          @reason = "NaN is a special value and is excluded from normal totals"
        end

        def analyze_infinity!
          @kind = :infinity
          @status = :infinity
          @reason_code = :infinity
          @reason_codes = [ :infinity ]
          @reason = "infinity is a special value and is excluded from normal totals"
        end

        def analyze_finite!(unsigned_high)
          @kind = :finite
          if (unsigned_high & COMBINATION_MASK) == ALTERNATE_FORM_MASK
            # IEEE 754 treats the alternate finite combination as a
            # non-canonical encoding of zero. BSON::Decimal128#to_s does the
            # same, so keep that behavior and retain the encoded exponent.
            @coefficient = 0
            @exponent = ((unsigned_high & 0x1fffe00000000000) >> 47) -
                        BSON::Decimal128::EXPONENT_OFFSET
          else
            @coefficient = ((unsigned_high & 0x1ffffffffffff) << 64) | @low
            @exponent = ((unsigned_high & 0x7fff800000000000) >> 49) -
                        BSON::Decimal128::EXPONENT_OFFSET
          end
          @declared_decimal_digits = [ -@exponent, 0 ].max
          evaluate_scale!
        end

        def evaluate_scale!
          target_scale = checker.decimal_digits
          shifted_exponent = @exponent + target_scale

          if shifted_exponent >= 0
            evaluate_positive_shift!(shifted_exponent)
          else
            evaluate_negative_shift!(-shifted_exponent)
          end
        end

        def evaluate_positive_shift!(shift)
          if @coefficient.zero?
            accept!(0, 0)
            return
          end

          unscaled = @coefficient * 10**shift
          integer_digits = integer_digits_used_by(unscaled)
          if integer_digits > checker.integer_digits
            reject_overflow!(integer_digits)
            return
          end

          accept!(unscaled, integer_digits)
        end

        def evaluate_negative_shift!(shift)
          if @coefficient.zero?
            accept!(0, 0)
            return
          end

          divisor = 10**shift
          remainder = @coefficient % divisor
          unscaled = @coefficient / divisor
          integer_digits = integer_digits_used_by(unscaled)
          overflow = integer_digits > checker.integer_digits

          unless remainder.zero?
            reject_remainder!(remainder, shift, integer_digits: overflow ? integer_digits : nil)
            return
          end

          if overflow
            reject_overflow!(integer_digits)
          else
            accept!(unscaled, integer_digits)
          end
        end

        def integer_digits_used_by(unscaled)
          return 0 if unscaled.zero?

          digits = unscaled.to_s.length
          return 0 if digits <= checker.decimal_digits

          digits - checker.decimal_digits
        end

        def accept!(scaled_integer, integer_digits)
          @scaled_integer = negative? ? -scaled_integer : scaled_integer
          @integer_digits_used = integer_digits
          @status = :accepted
          @reason_code = nil
          @reason_codes = []
          @reason = nil
        end

        def reject_overflow!(integer_digits, extra_reason = nil)
          @integer_digits_used = integer_digits
          @status = :integer_overflow
          @reason_code = :integer_overflow
          @reason_codes = [ :integer_overflow ]
          @reason_codes << extra_reason if extra_reason
          @reason = "integer part uses #{integer_digits} digits; " \
                    "column allows at most #{checker.integer_digits}"
          if extra_reason == :nonzero_remainder
            @reason += "; value also has nonzero digits below scale " \
                       "#{checker.decimal_digits}"
          end
        end

        def reject_remainder!(remainder, shift, integer_digits: nil)
          @remainder = remainder
          @extra_decimal_digits = shift
          @status = :nonzero_remainder
          @reason_code = :nonzero_remainder
          @reason_codes = [ :nonzero_remainder ]
          @reason = "value has nonzero digits below scale #{checker.decimal_digits} " \
                    "(remainder #{remainder}); exact storage is impossible"
          return unless integer_digits

          @integer_digits_used = integer_digits
          @reason_codes << :integer_overflow
          @reason += "; integer part also uses #{integer_digits} digits, " \
                     "column allows at most #{checker.integer_digits}"
        end
      end
    end
  end
end
