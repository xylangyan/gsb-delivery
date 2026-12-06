# frozen_string_literal: true

module GsbHandoff
  # A deterministic synthetic clock.
  #
  # Logical instants are decimal-second offsets from an integer Unix
  # anchor.  All hosts, paths and clocks in the fixture package are
  # synthetic, so the audit never consults the real wall clock when
  # deciding validity or order.
  #
  # Decimal offset strings (e.g. "103.25") are converted through
  # Rational so boundary comparisons such as +103.5 == expires+ are
  # exact.
  class Clock
    attr_reader :anchor_unix

    def initialize(anchor_unix)
      @anchor_unix = Integer(anchor_unix)
    end

    # Builds a Time for an offset given as a decimal string, Rational,
    # Integer or Float.
    def at(offset)
      Time.at(@anchor_unix) + rational_offset(offset)
    end

    # Returns the exact rational offset of a Time from the anchor.
    def rational_of(time)
      Rational(time.to_i - @anchor_unix) + time.subsec
    end

    # Formats a Time offset as a trimmed decimal string.
    def decimal_of(time)
      rational_to_decimal(rational_of(time))
    end

    # Parses a decimal offset string into an exact Rational.
    def rational_offset(value)
      case value
      when Rational
        value
      when Integer
        Rational(value)
      when Float
        Rational(value.to_s)
      when String
        text = value.strip
        if text.include?('.')
          whole, fraction = text.split('.', 2)
          fraction = fraction.sub(/0+\z/, '')
          if fraction.empty?
            Rational(Integer(whole))
          else
            Rational(Integer("#{whole}#{fraction}"), 10**fraction.length)
          end
        else
          Rational(Integer(text))
        end
      else
        raise ArgumentError, "unsupported clock offset: #{value.inspect}"
      end
    end

    # Converts a Rational to a trimmed decimal string when its
    # denominator only has factors of 2 and 5 (our fixture times are
    # exact decimals), otherwise a six-place representation.
    def rational_to_decimal(rational)
      return rational.numerator.to_s if rational.denominator == 1

      denominator = rational.denominator
      rest = denominator
      count2 = 0
      count5 = 0
      count2 += 1 while rest % 2 == 0 && (rest /= 2)
      count5 += 1 while rest % 5 == 0 && (rest /= 5)

      if rest == 1
        scale = [count2, count5].max
        scaled = rational * (10**scale)
        int = scaled.numerator / scaled.denominator
        sign = int.negative? ? '-' : ''
        digits = int.abs.to_s.rjust(scale + 1, '0')
        whole = scale.zero? ? digits : digits[0...-scale]
        frac = scale.zero? ? '' : digits[-scale..].sub(/0+\z/, '')
        return "#{sign}#{whole}#{frac.empty? ? '' : ".#{frac}"}"
      end

      format('%.6f', rational.to_f).sub(/0+\z/, '').sub(/\.\z/, '')
    end
  end
end
