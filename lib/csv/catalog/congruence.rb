# frozen_string_literal: true

class CSV
  class Catalog
    # A congruence of the form +line % modulus == remainder+.
    #
    # Congruences are combined with the Chinese remainder theorem.  Combining
    # congruences never expands a full period into memory, so moduli may be
    # large and need not divide one another.
    class Congruence
      attr_reader :modulus, :remainder

      def initialize(modulus, remainder = 0)
        unless modulus.is_a?(Integer) and modulus.positive?
          raise ArgumentError, "modulus must be a positive Integer: #{modulus.inspect}"
        end
        unless remainder.is_a?(Integer)
          raise ArgumentError, "remainder must be an Integer: #{remainder.inspect}"
        end
        if remainder.negative? or remainder >= modulus
          raise ArgumentError,
                "remainder must be in 0...#{modulus}: #{remainder.inspect}"
        end

        @modulus = modulus
        @remainder = remainder
        freeze
      end

      def ==(other)
        other.is_a?(self.class) and
          modulus == other.modulus and
          remainder == other.remainder
      end
      alias_method :eql?, :==

      def hash
        [self.class, modulus, remainder].hash
      end

      # Returns the smallest +x+ in <tt>[start, infinity)</tt> satisfying this
      # congruence, or +nil+ when +start+ is already past +stop+.
      def first_at_or_after(start, stop = nil)
        value = start + ((remainder - start) % modulus)
        return nil if stop and value >= stop
        value
      end

      # Returns the number of solutions in <tt>[start, stop)</tt>.
      def count_in(start, stop)
        return 0 if stop <= start
        first = first_at_or_after(start)
        return 0 if first.nil? or first >= stop
        (stop - first + modulus - 1) / modulus
      end

      class << self
        # Combines +congruences+ into a single congruence.  Returns +nil+ when
        # the congruences have no common solution.
        def combine(congruences)
          residue = 0
          period = 1

          congruences.each do |congruence|
            modulus = congruence.modulus
            remainder = congruence.remainder
            divisor = gcd(period, modulus)
            difference = remainder - residue
            return nil unless (difference % divisor).zero?

            left = period / divisor
            right = modulus / divisor
            factor = (difference / divisor) % right
            factor = (factor * invert(left % right, right)) % right
            residue = (residue + period * factor) % (period * right)
            period *= right
          end

          new(period, residue)
        end

        def gcd(a, b)
          while b != 0
            a, b = b, a % b
          end
          a
        end

        def invert(value, modulus)
          return 0 if modulus == 1

          old_r = value % modulus
          old_s = 1
          r = modulus
          s = 0
          while r != 0
            quotient = old_r / r
            old_r, r = r, old_r - quotient * r
            old_s, s = s, old_s - quotient * s
          end
          unless old_r == 1
            raise ArgumentError, "#{value} has no inverse modulo #{modulus}"
          end
          old_s % modulus
        end
      end
    end
  end
end
