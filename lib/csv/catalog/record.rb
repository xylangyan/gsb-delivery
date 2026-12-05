# frozen_string_literal: true

class CSV
  class Catalog
    # A parsed logical CSV record together with the FieldInfo data CSV
    # would have supplied when the source was read.
    class Record
      attr_reader :fields, :quoted, :lineno

      def initialize(fields, quoted = nil, lineno = nil)
        @fields = fields.dup.freeze
        @quoted = (quoted || Array.new(fields.size, false)).dup.freeze
        @lineno = lineno
        freeze
      end

      def field(index)
        fields[index]
      end

      def quoted?(index)
        quoted[index] || false
      end

      def size
        fields.size
      end

      def with_lineno(lineno)
        self.class.new(fields, quoted, lineno)
      end

      def to_a
        fields
      end

      def ==(other)
        other.is_a?(self.class) and
          fields == other.fields and quoted == other.quoted
      end
      alias_method :eql?, :==

      def hash
        [self.class, fields, quoted].hash
      end
    end
  end
end
