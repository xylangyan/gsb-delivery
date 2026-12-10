require "digest"
require "json"
require "date"
require "time"
require "openssl"
require "bigdecimal"

class Rollup
  module Ledger
    INFINITY = Float::INFINITY

    module Support
      module_function

      def coerce_date(value)
        case value
        when Date
          value
        when Time
          value.utc.to_date
        when DateTime
          value.to_date
        when String
          s = value.strip
          if s.match?(/\A\d{4}-\d{2}-\d{2}\z/)
            Date.parse(s)
          else
            Time.parse(s).utc.to_date
          end
        when Integer
          Date.new(value)
        else
          raise ArgumentError, "Cannot coerce #{value.inspect} to a date"
        end
      end

      def coerce_time(value, day = nil, hour = nil, minute = 0)
        if hour
          d = day ? coerce_date(day) : (value.is_a?(Date) ? value : coerce_date(value))
          return Time.utc(d.year, d.month, d.day, hour, minute)
        end
        case value
        when Time
          value.utc
        when Date
          Time.utc(value.year, value.month, value.day)
        when DateTime
          value.to_time.utc
        when String
          s = value.strip
          if s.match?(/\A\d{4}-\d{2}-\d{2}\z/)
            d = Date.parse(s)
            Time.utc(d.year, d.month, d.day)
          else
            Time.parse(s).utc
          end
        when Integer
          raise ArgumentError, "Integer time requires a day and hour" unless day
          d = coerce_date(day)
          Time.utc(d.year, d.month, d.day, value, minute)
        else
          raise ArgumentError, "Cannot coerce #{value.inspect} to a time"
        end
      end

      def normalize_amount(value)
        return nil if value.nil?
        case value
        when BigDecimal
          value
        when Integer, Float
          value
        when String
          v = value.to_s.strip
          if v.match?(/\A-?\d+\.\d+\z/)
            BigDecimal(v)
          else
            Kernel.Integer(v) rescue Float(v)
          end
        else
          value
        end
      end

      def amount_to_s(value)
        normalized = normalize_amount(value)
        return nil if normalized.nil?
        normalized.is_a?(BigDecimal) ? normalized.to_s("F") : normalized.to_s
      end

      def canonical(value)
        case value
        when Hash
          "{" + value.keys.sort_by(&:to_s).map { |k| "#{k.inspect}:#{canonical(value[k])}" }.join(",") + "}"
        when Array
          "[" + value.map { |v| canonical(v) }.join(",") + "]"
        when Time
          value.utc.iso8601
        when Date
          value.iso8601
        when BigDecimal
          value.to_s("F")
        when nil
          "null"
        when String
          value.inspect
        when Symbol
          value.to_s
        else
          value.to_s
        end
      end

      def canonical_json(value)
        JSON.generate(canonical_hash(value))
      end

      def canonical_hash(value)
        case value
        when Hash
          value.transform_keys(&:to_s).sort.to_h.transform_values { |v| canonical_hash(v) }
        when Array
          value.map { |v| canonical_hash(v) }
        when Time
          value.utc.iso8601
        when Date
          value.iso8601
        when BigDecimal
          value.to_s("F")
        when Rational
          value.denominator == 1 ? value.numerator : value.to_s
        when Float
          if value.infinite? == 1
            "Infinity"
          elsif value.infinite? == -1
            "-Infinity"
          else
            value
          end
        else
          value
        end
      end

      def fingerprint(value)
        Digest::SHA256.hexdigest(canonical_json(value))
      end

      def sign_payload(payload, secret = nil)
        canonical = canonical_json(payload)
        if secret && !secret.to_s.empty?
          OpenSSL::HMAC.hexdigest("SHA256", secret.to_s, canonical)
        else
          Digest::SHA256.hexdigest(canonical)
        end
      end

      def secure_equal?(a, b)
        return false if a.nil? || b.nil?
        a = a.to_s
        b = b.to_s
        return false if a.bytesize != b.bytesize
        result = 0
        a.bytes.zip(b.bytes) { |x, y| result |= x ^ y }
        result.zero?
      end

      def sum_amounts(tickets)
        tickets.reduce(0) { |sum, t| sum + normalize_amount(t.amount) }
      end

      def bounds_add(a, b)
        return INFINITY if a == INFINITY || b == INFINITY
        return -INFINITY if a == -INFINITY || b == -INFINITY
        a + b
      end

      def bounds_sub(a, b)
        return INFINITY if a == INFINITY && b != INFINITY
        return -INFINITY if a == -INFINITY && b != -INFINITY
        return -INFINITY if b == INFINITY && a != INFINITY
        return INFINITY if b == -INFINITY && a != -INFINITY
        return nil if (a == INFINITY && b == INFINITY) || (a == -INFINITY && b == -INFINITY)
        a - b
      end
    end
  end
end
