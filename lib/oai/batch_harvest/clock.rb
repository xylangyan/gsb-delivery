require 'securerandom'
require 'time'

module OAI
  module BatchHarvest
    # Injectable clock so tests can pin physical occurrence times and retry
    # ordering. Every record stores the physical moment at which it happened;
    # business batch identity is carried separately on every confirmation.
    class Clock
      def initialize(now = nil)
        @fixed = now.nil? ? nil : coerce_time(now)
        @mutex = Mutex.new
        @sequence = 0
      end

      # Current physical time. A fixed clock returns the same instant unless
      # #tick! is used; a real clock reads the system clock.
      def now
        return @fixed.dup if @fixed
        Time.now
      end

      # Advance a fixed clock by +seconds+ and return the new time.
      def advance!(seconds)
        raise Error, 'clock is not fixed' unless @fixed
        @fixed += seconds
        @fixed.dup
      end

      # Monotonic per-process ordering counter used when several records are
      # created within the same wall-clock instant.
      def next_sequence
        @mutex.synchronize { @sequence += 1 }
      end

      def iso8601(time = now)
        coerce_time(time).utc.strftime('%Y-%m-%dT%H:%M:%SZ')
      end

      def parse_iso(value)
        return nil if value.nil? || value.to_s.empty?
        Time.parse(value.to_s)
      end

      def self.id(prefix)
        prefix = prefix.to_s
        prefix.empty? ? SecureRandom.hex(8) : "#{prefix}_#{SecureRandom.hex(8)}"
      end

      private

      def coerce_time(value)
        return value.dup if value.is_a?(Time)
        return value.to_time if value.is_a?(DateTime)
        Time.parse(value.to_s)
      end
    end
  end
end
