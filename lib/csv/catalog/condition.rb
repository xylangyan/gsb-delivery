# frozen_string_literal: true

require_relative "congruence"

class CSV
  class Catalog
    # A condition that a single conversion step places on a field.
    #
    # A condition may inspect:
    # - +index+: zero-based column index (FieldInfo#index)
    # - +header+: column header (FieldInfo#header)
    # - +quoted+: whether the field was quoted (FieldInfo#quoted?)
    # - +value_class+: class of the value entering the step
    # - +original_class+: class of the raw value from the source
    # - +line+: a Congruence on FieldInfo#line
    #
    # Every specified facet must match.  A condition with no facets matches
    # every field.
    class Condition
      attr_reader :indexes, :headers, :quoted, :value_class, :original_class,
                  :line

      def initialize(index: nil,
                     header: nil,
                     headers: nil,
                     quoted: nil,
                     value_class: nil,
                     original_class: nil,
                     line: nil,
                     line_modulus: nil,
                     line_remainder: nil)
        unless quoted.nil? or quoted == true or quoted == false
          raise ArgumentError, "quoted must be true, false or nil: #{quoted.inspect}"
        end

        @indexes = normalize_indexes(index)
        @headers = normalize_headers(headers || header)
        @quoted = quoted
        @value_class = normalize_class(value_class)
        @original_class = normalize_class(original_class)
        @line = normalize_line(line, line_modulus, line_remainder)
        freeze
      end

      def match?(field_info, field, original_field)
        static_match?(field_info, field, original_field) and
          line_match?(field_info.line)
      end

      def static_match?(field_info, field, original_field)
        index_match?(field_info.index) and
          header_match?(field_info.header) and
          quoted_match?(field_info.quoted?) and
          class_match?(value_class, field) and
          class_match?(original_class, original_field)
      end

      def line_match?(line_number)
        line.nil? or line.remainder == line_number % line.modulus
      end

      def empty?
        indexes.nil? and headers.nil? and quoted.nil? and
          value_class.nil? and original_class.nil? and line.nil?
      end

      def to_h
        {
          index: indexes,
          header: headers,
          quoted: quoted,
          value_class: class_to_h(value_class),
          original_class: class_to_h(original_class),
          line: line && {modulus: line.modulus, remainder: line.remainder},
        }
      end

      private

      def normalize_indexes(index)
        case index
        when nil
          nil
        when Integer
          [index]
        when Range
          index.to_a
        when Array
          index.map {|i| Integer(i) }
        else
          raise ArgumentError,
                "index must be an Integer, Range or Array: #{index.inspect}"
        end
      end

      def normalize_headers(headers)
        case headers
        when nil
          nil
        when Array
          headers.freeze
        else
          [headers].freeze
        end
      end

      def normalize_class(klass)
        case klass
        when nil
          nil
        when Class, Module
          klass
        when String, Symbol
          CLASS_NAMES.fetch(klass.to_s) do
            raise ArgumentError, "unknown value class: #{klass.inspect}"
          end
        when Array
          klass.map {|k| normalize_class(k) }
        else
          raise ArgumentError,
                "value class must be a Class or a known name: #{klass.inspect}"
        end
      end

      def normalize_one_class(klass)
        normalize_class(klass)
      end

      def class_to_h(classes)
        return nil if classes.nil?
        Array(classes).map do |klass|
          if klass.is_a?(Array)
            klass.map {|k| class_name(k) }
          else
            class_name(klass)
          end
        end
      end

      def class_name(klass)
        case klass
        when String
          "string"
        when Integer
          "integer"
        when Float
          "float"
        when NilClass
          "nil"
        when TrueClass, FalseClass
          "boolean"
        else
          klass.name
        end
      end

      CLASS_NAMES = {
        "String" => String,
        "Integer" => Integer,
        "Float" => Float,
        "NilClass" => NilClass,
        "TrueClass" => TrueClass,
        "FalseClass" => FalseClass,
        "string" => String,
        "integer" => Integer,
        "float" => Float,
        "nil" => NilClass,
        "boolean" => [TrueClass, FalseClass],
        "numeric" => [Integer, Float],
      }.freeze

      def normalize_line(line, line_modulus, line_remainder)
        line = normalize_one_line(line) unless line.nil?
        if line_modulus or line_remainder
          unless line_modulus and line_remainder
            raise ArgumentError,
                  "line_modulus and line_remainder must be given together"
          end
          if line
            raise ArgumentError,
                  "line can't be mixed with line_modulus/line_remainder"
          end
          line = Congruence.new(line_modulus, line_remainder)
        end
        line
      end

      def normalize_one_line(line)
        case line
        when Congruence
          line
        when Hash
          modulus = line[:modulus] || line[:period]
          remainder = line[:remainder] || line[:residue]
          if modulus.nil? or remainder.nil?
            raise ArgumentError,
                  "line Hash requires modulus and remainder: #{line.inspect}"
          end
          Congruence.new(modulus, remainder)
        when Array
          unless line.size == 2
            raise ArgumentError,
                  "line Array must be [modulus, remainder]: #{line.inspect}"
          end
          Congruence.new(line[0], line[1])
        else
          raise ArgumentError,
                "line must be a Congruence, Hash or [modulus, remainder]: #{line.inspect}"
        end
      end

      def index_match?(index)
        indexes.nil? or indexes.include?(index)
      end

      def header_match?(header)
        headers.nil? or headers.include?(header)
      end

      def quoted_match?(quoted)
        self.quoted.nil? or self.quoted == !!quoted
      end

      def class_match?(classes, value)
        return true if classes.nil?
        classes = [classes] unless classes.is_a?(Array)
        classes.any? do |klass|
          if klass.is_a?(Array)
            klass.any? {|k| value.is_a?(k) }
          else
            value.is_a?(klass)
          end
        end
      end
    end
  end
end
