module Diffy
  # Grapheme level diff between a pair of UTF-8 strings.
  #
  # Where Diffy::Diff compares its input line by line, GraphemeDiff compares
  # a single pair of strings grapheme cluster by grapheme cluster.  Combining
  # marks (such as accents) are never split from their base character, and
  # grapheme clusters that are canonically equivalent under Unicode
  # normalization are treated as the same character: each side keeps its own
  # original spelling and the position is not marked as a change.
  #
  #   diff = Diffy::GraphemeDiff.new("A café & X", "A café & Y")
  #   diff.to_s(:color)
  #   # => "-A café & \e[31mX\e[0m\n+A café & \e[32mY\e[0m\n"
  #   diff.changes.first.left_range   # => 11...12
  #   diff.changes.first.right_range  # => 10...11
  #
  # All ranges are half open byte ranges ([start, finish)) into each side's
  # own input, so the original position of the same grapheme can be looked
  # up separately in both inputs.
  class GraphemeDiff
    # A contiguous run of grapheme clusters of one +type+.
    #
    # +type+ is one of +:equal+, +:delete+, +:insert+ or +:change+.
    # +left+ and +left_range+ describe the run within the first (old)
    # string, +right+ and +right_range+ within the second (new) string.
    # Ranges are half open byte ranges, e.g. 11...12.  The side that does
    # not take part in the segment (the new side of a deletion, the old
    # side of an insertion) is +nil+.
    Segment = Struct.new(
      :type, :left, :right, :left_range, :right_range,
      :keyword_init => true
    ) do
      def equal?
        type == :equal
      end
    end

    attr_reader :string1, :string2

    def initialize(string1, string2, options = {})
      @string1 = coerce(string1)
      @string2 = coerce(string2)
      @format = options[:format]
    end

    # Supported formats are :text (the default), :color and :html.
    def to_s(format = nil)
      format ||= @format || :text
      case format.to_sym
      when :text then text
      when :color then color
      when :html then html
      else
        fail ArgumentError, "Format #{format.inspect} is not a valid format"
      end
    end

    # All segments in order, together covering both inputs.
    def segments
      @segments ||= opcodes.map do |type, a_lo, a_hi, b_lo, b_hi|
        Segment.new(
          :type => type,
          :left => a_lo < a_hi ? left_graphemes[a_lo...a_hi].join : nil,
          :right => b_lo < b_hi ? right_graphemes[b_lo...b_hi].join : nil,
          :left_range =>
            a_lo < a_hi ? left_offsets[a_lo]...left_offsets[a_hi] : nil,
          :right_range =>
            b_lo < b_hi ? right_offsets[b_lo]...right_offsets[b_hi] : nil
        )
      end
    end

    # The segments that represent actual changes, i.e. everything but the
    # +:equal+ runs.
    def changes
      segments.reject(&:equal?)
    end

    private

    def coerce(string)
      string = string.to_s.dup
      unless string.encoding == Encoding::UTF_8
        utf8 = string.dup.force_encoding(Encoding::UTF_8)
        string = utf8 if utf8.valid_encoding?
      end
      string
    end

    def prefixes
      changes.empty? ? [' ', ' '] : ['-', '+']
    end

    def text
      old_prefix, new_prefix = prefixes
      "#{old_prefix}#{string1}\n#{new_prefix}#{string2}\n"
    end

    def color
      old_prefix, new_prefix = prefixes
      old_line = segments.map do |segment|
        case segment.type
        when :equal then segment.left
        when :delete, :change then "\e[31m#{segment.left}\e[0m"
        end
      end.join
      new_line = segments.map do |segment|
        case segment.type
        when :equal then segment.right
        when :insert, :change then "\e[32m#{segment.right}\e[0m"
        end
      end.join
      "#{old_prefix}#{old_line}\n#{new_prefix}#{new_line}\n"
    end

    def html
      lines =
        if changes.empty?
          [unchanged_line(string1), unchanged_line(string2)]
        else
          [
            %'    <li class="del"><del>#{html_side(:left)}</del></li>',
            %'    <li class="ins"><ins>#{html_side(:right)}</ins></li>',
          ]
        end
      %'<div class="diff">\n  <ul>\n#{lines.join("\n")}\n  </ul>\n</div>\n'
    end

    def unchanged_line(string)
      %'    <li class="unchanged"><span>#{ERB::Util.h(string)}</span></li>'
    end

    def html_side(side)
      segments.map do |segment|
        text = side == :left ? segment.left : segment.right
        next if text.nil?
        escaped = ERB::Util.h(text)
        segment.equal? ? escaped : "<strong>#{escaped}</strong>"
      end.join
    end

    def left_graphemes
      @left_graphemes ||= string1.each_grapheme_cluster.to_a
    end

    def right_graphemes
      @right_graphemes ||= string2.each_grapheme_cluster.to_a
    end

    def left_keys
      @left_keys ||= left_graphemes.map { |grapheme| canonical(grapheme) }
    end

    def right_keys
      @right_keys ||= right_graphemes.map { |grapheme| canonical(grapheme) }
    end

    # Grapheme clusters compare by canonical equivalence, so the two
    # spellings of e.g. é (U+00E9 and e followed by U+0301) match while
    # each side still displays its own original characters.
    def canonical(grapheme)
      grapheme.unicode_normalize(:nfd)
    end

    def left_offsets
      @left_offsets ||= byte_offsets(left_graphemes)
    end

    def right_offsets
      @right_offsets ||= byte_offsets(right_graphemes)
    end

    def byte_offsets(graphemes)
      offsets = [0]
      graphemes.each { |grapheme| offsets << offsets[-1] + grapheme.bytesize }
      offsets
    end

    def opcodes
      @opcodes ||= [].tap do |ops|
        build_opcodes(0, left_graphemes.size, 0, right_graphemes.size, ops)
      end
    end

    # Matching blocks are the longest runs of canonically equal grapheme
    # clusters.  Equally long matches are resolved by the earliest start in
    # the old string, then by the earliest start in the new string.
    def build_opcodes(a_lo, a_hi, b_lo, b_hi, ops)
      size, i, j = longest_match(a_lo, a_hi, b_lo, b_hi)
      if size.zero?
        if a_lo < a_hi && b_lo < b_hi
          ops << [:change, a_lo, a_hi, b_lo, b_hi]
        elsif a_lo < a_hi
          ops << [:delete, a_lo, a_hi, b_lo, b_lo]
        elsif b_lo < b_hi
          ops << [:insert, a_lo, a_lo, b_lo, b_hi]
        end
        return
      end
      build_opcodes(a_lo, i, b_lo, j, ops)
      ops << [:equal, i, i + size, j, j + size]
      build_opcodes(i + size, a_hi, j + size, b_hi, ops)
    end

    def longest_match(a_lo, a_hi, b_lo, b_hi)
      best_size, best_i, best_j = 0, a_lo, b_lo
      previous = Array.new(b_hi + 1, 0)
      (a_hi - 1).downto(a_lo) do |i|
        current = Array.new(b_hi + 1, 0)
        (b_hi - 1).downto(b_lo) do |j|
          next unless left_keys[i] == right_keys[j]
          size = previous[j + 1] + 1
          current[j] = size
          if size > best_size ||
              (size == best_size && (i < best_i || (i == best_i && j < best_j)))
            best_size, best_i, best_j = size, i, j
          end
        end
        previous = current
      end
      [best_size, best_i, best_j]
    end
  end
end
