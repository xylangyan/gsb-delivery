require "dotenv/review/scanner"

module Dotenv
  module Review
    # A resolved, queryable view of one revision of a `.env` text.
    #
    # Resolution mirrors Dotenv::Parser (quote handling, newline expansion,
    # unescaping and variable substitution) but is performed against an
    # explicit base environment — empty by default — so reviews are
    # reproducible and never leak the process ENV. Values are resolved with
    # overwrite semantics: assignments in the text always win.
    class Index
      # Mirrors Dotenv::Substitutions::Variable::VARIABLE, which is defined
      # on a singleton class and not reachable from outside.
      VARIABLE = /
        (\\)?         # is it escaped with a backslash?
        (\$)          # literal $
        (?!\()        # shouldn't be followed by parenthesis
        \{?           # allow brace wrapping
        ([A-Z0-9_]+)? # optional alpha nums
        \}?           # closing brace
      /xi

      Assignment = Data.define(:key, :value, :range, :key_range, :value_range, :content_range, :quote, :export, :occurrence)

      ResolutionError = Data.define(:key, :range, :message)

      Occurrence = Data.define(:nature, :range, :key, :value)

      attr_reader :text, :events, :assignments, :resolution_errors

      def self.build(text, env: {})
        new(text, env: env)
      end

      def initialize(text, events: nil, env: {})
        @text = text.b
        @env = env
        @events = events || Scanner.new(@text).events
        @assignments = []
        @resolution_errors = []
        @hash = {}
        resolve!
      end

      def [](key)
        @hash[key]
      end

      def key?(key)
        @hash.key?(key)
      end

      def keys
        @hash.keys
      end

      def to_h
        @hash.dup
      end

      def assignments_for(key)
        @assignments.select { |assignment| assignment.key == key }
      end

      def assignment_at(range)
        @assignments.find { |assignment| assignment.range == range }
      end

      # Assignments whose raw value references +key+.
      def dependents_of(key)
        @assignments.select { |assignment| references_of(assignment).include?(key) }
      end

      # Variable names referenced by the raw value of an assignment.
      def references_of(assignment)
        return [] unless assignment.value_range
        return [] if assignment.quote == "'"

        raw = normalize(@text.byteslice(assignment.value_range)).strip
        raw = raw[1...-1] if assignment.quote
        refs = []
        raw.scan(VARIABLE) do |escaped, _dollar, name|
          refs << name if escaped.nil? && name
        end
        refs
      end

      # Every real occurrence of +key+ in this revision: genuine assignments
      # plus same-named lines swallowed inside a quoted value, in source
      # order.
      def occurrences_of(key)
        found = assignments_for(key).map do |assignment|
          Occurrence.new(nature: :assignment, range: assignment.range, key: key, value: assignment.value)
        end
        @events.each do |event|
          next unless event.type == :value_content
          line = @text.byteslice(event.range)
          if line =~ /\A\s*(?:export\s+)?([\w.]+)\s*[=:]/ && Regexp.last_match(1).force_encoding(Encoding::UTF_8) == key
            found << Occurrence.new(nature: :value_content, range: event.range, key: key, value: nil)
          end
        end
        found.sort_by { |occurrence| occurrence.range.begin }
      end

      # Explains every real occurrence of +key+ in this revision, its final
      # value and the assignments that consume it.
      def receipt(key)
        {
          key: key,
          occurrences: occurrences_of(key),
          value: @hash[key],
          dependents: dependents_of(key)
        }
      end

      private

      def resolve!
        counts = Hash.new(0)
        @events.each do |event|
          next unless event.type == :match

          if event.export && event.value_range.nil?
            unless @hash.member?(event.key)
              line = @text.byteslice(event.range)
              @resolution_errors << ResolutionError.new(
                key: event.key,
                range: event.range,
                message: "Line #{line.inspect} has an unset variable"
              )
            end
            next
          end

          raw = event.value_range ? normalize(@text.byteslice(event.value_range)) : ""
          value = parse_value(raw)
          @hash[event.key] = value
          counts[event.key] += 1
          @assignments << Assignment.new(
            key: event.key,
            value: value,
            range: event.range,
            key_range: event.key_range,
            value_range: event.value_range,
            content_range: event.content_range,
            quote: event.quote,
            export: event.export,
            occurrence: counts[event.key]
          )
        end
      end

      # Mirrors Dotenv::Parser#parse_value.
      def parse_value(raw)
        value = raw.strip.sub(Dotenv::Parser::QUOTED_STRING, '\2')
        quote = Regexp.last_match(1)
        value = expand_newlines(value) if quote == '"'
        if quote != "'"
          value = unescape_characters(value)
          value = substitute_variables(value)
        end
        value.force_encoding(Encoding::UTF_8)
      end

      def unescape_characters(value)
        value.gsub(/\\([^$])/, '\1')
      end

      def substitute_variables(value)
        value.gsub(VARIABLE) do |variable|
          match = Regexp.last_match
          if match[1] == "\\"
            variable[1..]
          elsif match[3]
            @hash[match[3]] || @env[match[3]] || ""
          else
            variable
          end
        end
      end

      def expand_newlines(value)
        if (@hash["DOTENV_LINEBREAK_MODE"] || @env["DOTENV_LINEBREAK_MODE"]) == "legacy"
          value.gsub('\n', "\n").gsub('\r', "\r")
        else
          value.gsub('\n', "\\\\\\n").gsub('\r', "\\\\\\r")
        end
      end

      # The parser normalizes line breaks before parsing; ranges still point
      # at the original bytes, only resolved values see normalized text.
      def normalize(raw)
        raw.gsub(/\r\n?/, "\n")
      end
    end
  end
end
