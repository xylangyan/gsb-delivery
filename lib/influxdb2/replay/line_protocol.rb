# frozen_string_literal: true

module InfluxDB2
  module Replay
    # Minimal, strict parser for the line protocol bodies archived by the
    # original collector. Escaping follows the InfluxDB line protocol rules:
    # backslash escapes in measurement/tag/field keys and quoted string values.
    module LineProtocol
      ParseError = Class.new(StandardError)

      module_function

      # @param line [String] one line protocol line (no trailing newline)
      # @return [Hash] parsed representation with symbol keys
      def parse(line)
        raise ParseError, 'empty line' if line.nil? || line.empty?

        head, fields_part, stamp_part = split_sections(line)
        measurement, tags = parse_head(head)
        fields = parse_fields(fields_part)
        raise ParseError, 'line has no fields' if fields.empty?
        raise ParseError, 'line has no timestamp' if stamp_part.nil? || stamp_part.strip.empty?
        unless stamp_part.match?(/\A-?\d+\z/)
          raise ParseError, "unable to parse timestamp '#{stamp_part}'"
        end

        { measurement: measurement, tags: tags, fields: fields, timestamp: stamp_part.to_i }
      end

      # Splits a line into [head, fields_section, timestamp_section] on the
      # first two unescaped spaces that are outside quoted field values.
      def split_sections(line)
        sections = []
        in_quotes = false
        start = 0
        index = 0
        while index < line.length
          char = line[index]
          if char == '\\'
            index += 2
            next
          end
          in_quotes = !in_quotes if char == '"'
          if char == ' ' && !in_quotes
            sections << line[start...index]
            start = index + 1
            break if sections.length == 2
          end
          index += 1
        end
        sections << line[start..]
        raise ParseError, 'line has no field section' if sections.length < 2

        sections
      end

      def parse_head(head)
        tokens = split_unescaped(head, ',')
        measurement = unescape_key(tokens.first)
        raise ParseError, 'missing measurement' if measurement.nil? || measurement.empty?

        tags = {}
        tokens[1..].each do |token|
          eq = first_unescaped(token, '=')
          raise ParseError, "malformed tag '#{token}'" if eq.nil? || eq.zero?

          key = unescape_key(token[0...eq])
          value = unescape_key(token[(eq + 1)..])
          tags[key] = value
        end
        [measurement, tags]
      end

      def parse_fields(fields_part)
        fields = {}
        split_unescaped(fields_part, ',').each do |token|
          eq = first_unescaped(token, '=')
          raise ParseError, "malformed field '#{token}'" if eq.nil? || eq.zero?

          key = unescape_key(token[0...eq])
          type, value = classify_value(token[(eq + 1)..])
          fields[key] = { type: type, value: value }
        end
        fields
      end

      def classify_value(raw)
        if quoted_string?(raw)
          [:string, unescape_string(raw[1...-1])]
        elsif raw == 'true' || raw == 'false'
          [:boolean, raw == 'true']
        elsif (match = raw.match(/\A(-?\d+)i\z/))
          [:integer, match[1].to_i]
        elsif (match = raw.match(/\A(\d+)u\z/))
          [:unsigned, match[1].to_i]
        elsif float_token?(raw)
          [:float, raw.to_f]
        else
          raise ParseError, "unable to parse field value '#{raw}'"
        end
      end

      def quoted_string?(raw)
        raw.length >= 2 && raw.start_with?('"') && raw.end_with?('"')
      end

      def float_token?(raw)
        return true if %w[NaN +Inf -Inf].include?(raw)

        !raw.match?(/\A-?\d+i\z/) &&
          !raw.match?(/\A\d+u\z/) &&
          raw.match?(/\A[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?\z/)
      end

      def split_unescaped(text, separator)
        tokens = []
        in_quotes = false
        start = 0
        index = 0
        while index < text.length
          char = text[index]
          if char == '\\'
            index += 2
            next
          end
          in_quotes = !in_quotes if char == '"'
          if char == separator && !in_quotes
            tokens << text[start...index]
            start = index + 1
          end
          index += 1
        end
        tokens << text[start..]
        tokens
      end

      def first_unescaped(text, symbol)
        in_quotes = false
        index = 0
        while index < text.length
          char = text[index]
          if char == '\\'
            index += 2
            next
          end
          in_quotes = !in_quotes if char == '"'
          return index if char == symbol && !in_quotes

          index += 1
        end
        nil
      end

      def unescape_key(value)
        value.gsub(/\\(.)/, '\1')
      end

      def unescape_string(value)
        value.gsub(/\\(["\\])/, '\1')
      end
    end
  end
end
