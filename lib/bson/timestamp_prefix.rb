# frozen_string_literal: true

module BSON
  # A byte prefix of the eight-byte on-the-wire encoding of a BSON
  # Timestamp.
  #
  # A Timestamp is encoded as its increment in little-endian order followed
  # by its seconds in little-endian order. A prefix of length n names every
  # Timestamp whose first n encoded bytes equal this prefix. The empty
  # prefix names every Timestamp.
  #
  # Prefixes sort by their raw bytes, which is the order the historical
  # directory consumes.
  class TimestampPrefix
    include Comparable

    # The length of a complete Timestamp encoding.
    LENGTH = 8

    # @return [ String ] The prefix bytes.
    attr_reader :bytes

    # @param [ String, Array<Integer> ] bytes The prefix bytes.
    def initialize(bytes)
      bytes = bytes.pack('C*') if bytes.is_a?(::Array)
      unless bytes.is_a?(::String)
        raise ArgumentError, 'prefix bytes must be a String or byte Array'
      end

      bytes = bytes.dup
      unless bytes.encoding == ::Encoding::BINARY
        bytes = bytes.force_encoding(::Encoding::BINARY)
      end
      if bytes.bytesize > LENGTH
        raise ArgumentError, "a Timestamp prefix has at most #{LENGTH} bytes"
      end

      @bytes = bytes.freeze
      freeze
    end

    class << self
      # @param [ TimestampPrefix, String, Array<Integer>, Timestamp ] value
      #   The prefix.
      # @return [ TimestampPrefix ] The prefix.
      def coerce(value)
        return value if value.is_a?(self)
        if value.is_a?(Timestamp)
          return complete_for(value)
        end

        new(value)
      end

      # The empty prefix, which names every Timestamp.
      #
      # @return [ TimestampPrefix ] The prefix.
      def all
        EMPTY
      end

      # The complete prefix of a Timestamp.
      #
      # @param [ Timestamp ] timestamp The timestamp.
      # @return [ TimestampPrefix ] The complete prefix.
      def complete_for(timestamp)
        unless timestamp.is_a?(Timestamp)
          raise ArgumentError, 'expected a BSON::Timestamp'
        end

        new(timestamp.to_bson.to_s)
      end

      # The complete prefix for a seconds/increment pair.
      #
      # @param [ Integer ] seconds The seconds component.
      # @param [ Integer ] increment The increment component.
      # @return [ TimestampPrefix ] The complete prefix.
      def for_parts(seconds, increment)
        new(Timestamp.new(seconds, increment).to_bson.to_s)
      end

      # Parses a prefix written as hexadecimal bytes, optionally separated.
      #
      # @param [ String ] hex The hexadecimal representation.
      # @return [ TimestampPrefix ] The prefix.
      def parse(hex)
        cleaned = hex.to_s.gsub(/[^0-9a-fA-F]/, '')
        if cleaned.length.odd? || cleaned.length > LENGTH * 2
          raise ArgumentError, "invalid Timestamp prefix hex: #{hex.inspect}"
        end

        new(cleaned.scan(/../).map { |pair| pair.to_i(16) })
      end
    end

    EMPTY = new('').freeze

    # @return [ Integer ] The number of bytes in the prefix.
    def length
      bytes.bytesize
    end
    alias_method :size, :length

    # @return [ true, false ] Whether this is the empty prefix.
    def empty?
      bytes.empty?
    end

    # @return [ true, false ] Whether this prefix names one Timestamp.
    def complete?
      length == LENGTH
    end

    # The number of complete Timestamps named by this prefix.
    #
    # @return [ Integer ] The count.
    def cardinality
      1 << (8 * (LENGTH - length))
    end

    # Whether every Timestamp named by this prefix is also named by the
    # other prefix.
    #
    # @param [ TimestampPrefix, String, Array<Integer> ] other The other.
    # @return [ true, false ] Whether this prefix is contained by the other.
    def covered_by?(other)
      other = self.class.coerce(other)
      return true if other.empty?
      return false if length < other.length

      bytes.start_with?(other.bytes)
    end

    # Whether the two prefixes name at least one common Timestamp.
    #
    # @param [ TimestampPrefix, String, Array<Integer> ] other The other.
    # @return [ true, false ] Whether the prefixes overlap.
    def overlaps?(other)
      other = self.class.coerce(other)
      shorter, longer = length <= other.length ? [self, other] : [other, self]
      longer.bytes.start_with?(shorter.bytes)
    end

    # The prefix extended by one byte.
    #
    # @param [ Integer ] byte The byte to append.
    # @return [ TimestampPrefix ] The extended prefix.
    def child(byte)
      if complete?
        raise ArgumentError, 'cannot extend a complete prefix'
      end
      if byte < 0 || byte > 255
        raise RangeError, 'byte must be between 0 and 255'
      end

      self.class.new(bytes + [byte].pack('C'))
    end

    # The immediate children of this prefix in byte order.
    #
    # @return [ Array<TimestampPrefix> ] The children.
    def children
      (0..255).map { |byte| child(byte) }
    end

    # The complete Timestamp named by this prefix. The bytes are read back
    # through the regular BSON Timestamp decoder so the historical unsigned
    # seconds and increment semantics are preserved.
    #
    # @return [ Timestamp ] The timestamp.
    def to_timestamp
      unless complete?
        raise ArgumentError, 'a complete eight-byte prefix is required'
      end

      Timestamp.from_bson(ByteBuffer.new(bytes))
    end

    # The seconds component of a complete prefix.
    #
    # @return [ Integer ] The seconds.
    def seconds
      to_timestamp.seconds
    end

    # The increment component of a complete prefix.
    #
    # @return [ Integer ] The increment.
    def increment
      to_timestamp.increment
    end

    # Lowercase hexadecimal bytes.
    #
    # @param [ String ] separator The byte separator.
    # @return [ String ] The hexadecimal representation.
    def to_hex(separator = '')
      bytes.unpack('C*').map { |byte| format('%02x', byte) }.join(separator)
    end

    # @return [ String ] The hexadecimal representation without separators.
    def to_s
      to_hex
    end

    # @return [ String ] A readable representation.
    def inspect
      "#<BSON::TimestampPrefix #{hex_or_all}>"
    end

    # Compare prefixes by raw bytes.
    #
    # @param [ TimestampPrefix ] other The other prefix.
    # @return [ Integer, nil ] The comparison.
    def <=>(other)
      return nil unless other.is_a?(TimestampPrefix)

      bytes <=> other.bytes
    end

    # @param [ Object ] other The other object.
    # @return [ true, false ] Whether the prefixes are identical.
    def eql?(other)
      other.is_a?(TimestampPrefix) && bytes == other.bytes
    end

    # @return [ Integer ] The hash code.
    def hash
      [self.class, bytes].hash
    end

    private

    def hex_or_all
      empty? ? '(all)' : to_hex(' ')
    end
  end
end
