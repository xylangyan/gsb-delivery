module Dotenv
  module Review
    # Human-readable review report for one revision. Findings are grouped
    # into matches, bad lines, value content and resolution failures, each
    # located with a half-open byte range into the original file.
    class Report
      attr_reader :index

      def initialize(index)
        @index = index
      end

      def matches
        @index.events.select { |event| event.type == :match }
      end

      def bad_lines
        @index.events.select { |event| event.type == :bad_line }
      end

      def value_contents
        @index.events.select { |event| event.type == :value_content }
      end

      def resolution_errors
        @index.resolution_errors
      end

      def to_h
        {
          matches: matches.map { |event| match_entry(event) },
          bad_lines: bad_lines.map { |event| range_entry(event) },
          value_contents: value_contents.map { |event| range_entry(event).merge(key: event.key) },
          resolution_errors: resolution_errors.map do |error|
            {key: error.key, range: range_to_a(error.range), message: error.message}
          end
        }
      end

      def to_s
        lines = ["== Matches =="]
        matches.each do |event|
          assignment = @index.assignment_at(event.range)
          if assignment
            lines << "#{assignment.key} #{fmt(assignment.range)} = #{assignment.value.inspect}"
          else
            lines << "#{event.key} #{fmt(event.range)} (export, no value)"
          end
        end
        lines << "== Bad lines =="
        bad_lines.each { |event| lines << "#{fmt(event.range)} #{slice(event.range).inspect}" }
        lines << "== Value content =="
        value_contents.each { |event| lines << "#{event.key} #{fmt(event.range)} #{slice(event.range).inspect}" }
        lines << "== Resolution errors =="
        resolution_errors.each { |error| lines << "#{error.key} #{fmt(error.range)} #{error.message}" }
        lines.join("\n")
      end

      private

      def match_entry(event)
        assignment = @index.assignment_at(event.range)
        entry = {key: event.key, range: range_to_a(event.range), export: event.export}
        assignment ? entry.merge(value: assignment.value) : entry
      end

      def range_entry(event)
        {range: range_to_a(event.range), bytes: slice(event.range)}
      end

      def range_to_a(range)
        [range.begin, range.end]
      end

      def fmt(range)
        "[#{range.begin}, #{range.end})"
      end

      def slice(range)
        @index.text.byteslice(range).force_encoding(Encoding::UTF_8)
      end
    end
  end
end
