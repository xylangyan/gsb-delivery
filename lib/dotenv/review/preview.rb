module Dotenv
  module Review
    # Incremental re-review of a large `.env` text after a small correction.
    #
    # The text is divided into independent blocks of +block_lines+ lines.
    # When a correction arrives, only the blocks overlapping the edit — plus
    # any further region a multiline value swallows before the event stream
    # realigns with the previous review — are scanned again. Untouched
    # blocks keep their previously recorded events (shifted by the byte
    # delta), so affected results are available without processing every
    # independent block. The previous index is left untouched and stays
    # queryable for blocks the correction cannot affect.
    class Preview
      Result = Data.define(:affected, :index, :rescanned_blocks, :reused_blocks)

      attr_reader :text, :index, :block_lines, :blocks

      def initialize(text, block_lines: 200, env: {})
        @env = env
        @block_lines = block_lines
        @text = text.b
        @events = Scanner.new(@text).events
        @index = Index.new(@text, events: @events, env: @env)
        @blocks = compute_blocks(@text)
      end

      # Previews +new_text+ against the current revision. Yields each
      # affected change as soon as it is found when a block is given, and
      # returns a Result with the affected changes, the new index and the
      # blocks that had to be rescanned versus reused.
      def update(new_text)
        new_text = new_text.b
        old_text = @text
        delta = new_text.bytesize - old_text.bytesize
        prefix = common_prefix(old_text, new_text)
        suffix = common_suffix(old_text, new_text, prefix)
        suffix_start_old = old_text.bytesize - suffix

        restart = restart_offset(prefix)
        rescanned, realign_old = rescan(new_text, restart, delta, suffix_start_old)

        prefix_events = @events.select { |event| event.range.end <= restart }
        reused_events = realign_old ? shift_events(@events.select { |event| event.range.begin >= realign_old }, delta) : []
        new_events = prefix_events + rescanned + reused_events
        new_index = Index.new(new_text, events: new_events, env: @env)

        affected = []
        Comparison.new(@index, new_index).changes.each do |change|
          yield change if block_given?
          affected << change
        end

        realign_new = realign_old ? realign_old + delta : new_text.bytesize
        rescanned_blocks = blocks_overlapping(restart...realign_new, new_text)
        result = Result.new(
          affected: affected,
          index: new_index,
          rescanned_blocks: rescanned_blocks,
          reused_blocks: (0...compute_blocks(new_text).size).to_a - rescanned_blocks
        )

        @text = new_text
        @events = new_events
        @top_events = nil
        @index = new_index
        @blocks = compute_blocks(new_text)
        result
      end

      private

      # Rescans +new_text+ from +restart+ and stops as soon as the event
      # stream realigns with the previous review inside the unchanged
      # suffix. Returns [events, realign_offset_in_old_text]. A quoted
      # match only realigns once its value contents have been emitted too.
      def rescan(new_text, restart, delta, suffix_start_old)
        events = []
        pending = nil
        Scanner.new(new_text).each_event(from: restart) do |event|
          if pending && !(event.type == :value_content && event.range.end <= pending[:match_end])
            return [events, pending[:old_pos]]
          end
          events << event
          next if event.type == :value_content

          old_pos = event.range.end - delta
          next unless old_pos >= suffix_start_old && !inside_top_event?(old_pos)
          if event.type == :match && event.quote && event.content_range && event.content_range.begin < event.content_range.end
            pending = {old_pos: old_pos, match_end: event.range.end}
          else
            return [events, old_pos]
          end
        end
        [events, pending && pending[:old_pos]]
      end

      # Byte offset where rescanning must start: the beginning of the
      # top-level event containing the first changed byte (a multiline
      # value may start long before the edit), or the start of the changed
      # line when it falls between events.
      def restart_offset(pos)
        containing = top_events.find { |event| event.range.begin <= pos && pos < event.range.end }
        return containing.range.begin if containing
        return 0 if pos == 0

        newline = @text.rindex("\n", pos - 1)
        newline ? newline + 1 : 0
      end

      def inside_top_event?(pos)
        top_events.any? { |event| event.range.begin < pos && pos < event.range.end }
      end

      def top_events
        @top_events ||= @events.reject { |event| event.type == :value_content }
      end

      def shift_events(events, delta)
        return events if delta == 0
        events.map do |event|
          event.with(
            range: shift_range(event.range, delta),
            key_range: event.key_range && shift_range(event.key_range, delta),
            value_range: event.value_range && shift_range(event.value_range, delta),
            content_range: event.content_range && shift_range(event.content_range, delta)
          )
        end
      end

      def shift_range(range, delta)
        (range.begin + delta)...(range.end + delta)
      end

      def common_prefix(a, b)
        limit = [a.bytesize, b.bytesize].min
        i = 0
        i += 1 while i < limit && a.getbyte(i) == b.getbyte(i)
        i
      end

      def common_suffix(a, b, prefix)
        limit = [a.bytesize, b.bytesize].min - prefix
        i = 0
        i += 1 while i < limit && a.getbyte(a.bytesize - 1 - i) == b.getbyte(b.bytesize - 1 - i)
        i
      end

      def compute_blocks(text)
        blocks = []
        block_start = 0
        offset = 0
        count = 0
        text.each_line do |line|
          offset += line.bytesize
          count += 1
          if count == @block_lines
            blocks << (block_start...offset)
            block_start = offset
            count = 0
          end
        end
        blocks << (block_start...offset) if block_start < offset
        blocks
      end

      def blocks_overlapping(range, text)
        compute_blocks(text).each_with_index.select do |block, _i|
          block.begin < range.end && range.begin < block.end
        end.map(&:last)
      end
    end
  end
end
