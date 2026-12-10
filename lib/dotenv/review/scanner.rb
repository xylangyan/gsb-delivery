require "dotenv/parser"

module Dotenv
  module Review
    # Scans the original bytes of a `.env` text and records where every
    # syntactic element actually lives. Unlike Dotenv::Parser the text is
    # scanned as-is: line endings (CRLF included) are preserved so every
    # range is a half-open byte range (`start...end`) into the unmodified
    # source.
    #
    # Emitted event types:
    #   :match            an assignment (or bare export) matched by the parser grammar
    #   :bad_line         a line the grammar cannot match
    #   :comment          a legal comment line outside any value
    #   :value_content    a physical line swallowed inside a quoted value
    class Scanner
      Event = Data.define(:type, :range, :key, :key_range, :value_range, :content_range, :quote, :export) do
        def initialize(type:, range:, key: nil, key_range: nil, value_range: nil, content_range: nil, quote: nil, export: false)
          super
        end
      end

      LINE = Dotenv::Parser::LINE
      WHITESPACE = [0x20, 0x09, 0x0a, 0x0b, 0x0c, 0x0d].freeze
      CARRIAGE_RETURN = 0x0d
      DOUBLE_QUOTE = 0x22
      SINGLE_QUOTE = 0x27

      attr_reader :text

      def initialize(text)
        @text = text.b
      end

      def events(from: 0)
        each_event(from: from).to_a
      end

      # Yields events in source order. Pass +from+ to resume scanning at a
      # byte offset known to be a clean event boundary (e.g. the start of a
      # previously recorded event).
      def each_event(from: 0, &block)
        return enum_for(:each_event, from: from) unless block

        pos = from
        while (match = LINE.match(text, pos))
          emit_gap(pos...match.begin(0), &block) if match.begin(0) > pos
          event = match_event(match)
          block.call event
          emit_value_contents(event, &block)
          # Continue from the trimmed end: anything the grammar absorbed
          # beyond the match's own line is classified on its own.
          pos = event.range.end
        end
        emit_gap(pos...text.bytesize, &block) if text.bytesize > pos
        self
      end

      private

      def match_event(match)
        value_range = match[:value] ? (match.begin(:value)...match.end(:value)) : nil
        quote, content_range = analyze_value(value_range)
        content_end = value_range ? value_range.end : match.end(:key)
        Event.new(
          type: :match,
          range: match.begin(0)...trim_end(match.end(0), content_end),
          key: match[:key].force_encoding(Encoding::UTF_8),
          key_range: match.begin(:key)...match.end(:key),
          value_range: value_range,
          content_range: content_range,
          quote: quote,
          export: !match[:export].nil?
        )
      end

      # The grammar's trailing `\s*` happily absorbs the line break and any
      # blank or comment lines that follow. For review purposes a match
      # ends on its own line, so following lines stay visible on their own.
      def trim_end(grammar_end, content_end)
        line_end = text.index("\n", content_end) || text.bytesize
        grammar_end <= line_end ? grammar_end : line_end
      end

      # Returns [quote, content_range] where content_range covers the raw
      # bytes of the value without surrounding whitespace and, for quoted
      # values, without the quotes themselves.
      def analyze_value(value_range)
        return [nil, nil] unless value_range

        offset = value_range.begin
        offset += 1 while offset < value_range.end && WHITESPACE.include?(text.getbyte(offset))
        first = text.getbyte(offset)
        if first == DOUBLE_QUOTE || first == SINGLE_QUOTE
          [first.chr, (offset + 1)...(value_range.end - 1)]
        else
          finish = value_range.end
          finish -= 1 while finish > offset && WHITESPACE.include?(text.getbyte(finish - 1))
          [nil, offset...finish]
        end
      end

      # Every physical line inside a quoted value is content of that value,
      # never an independent assignment or comment.
      def emit_value_contents(event, &block)
        return unless event.quote && event.content_range
        limit = event.content_range.end
        offset = event.content_range.begin
        return unless offset < limit

        loop do
          newline = text.index("\n", offset)
          line_end = (newline && newline < limit) ? newline : limit
          content_end = line_end
          content_end -= 1 if content_end > offset && text.getbyte(content_end - 1) == CARRIAGE_RETURN
          block.call Event.new(type: :value_content, range: offset...content_end, key: event.key)
          break unless newline && newline < limit
          offset = newline + 1
        end
      end

      # Whatever the grammar did not match is classified line by line.
      def emit_gap(range)
        offset = range.begin
        while offset < range.end
          newline = text.index("\n", offset)
          line_end = (newline && newline < range.end) ? newline : range.end
          content_end = line_end
          content_end -= 1 if content_end > offset && text.getbyte(content_end - 1) == CARRIAGE_RETURN
          line_range = offset...content_end
          bytes = text.byteslice(line_range)
          if bytes =~ /\A\s*#/
            yield Event.new(type: :comment, range: line_range)
          elsif bytes !~ /\A\s*\z/
            yield Event.new(type: :bad_line, range: line_range)
          end
          break unless newline && newline < range.end
          offset = newline + 1
        end
      end
    end
  end
end
