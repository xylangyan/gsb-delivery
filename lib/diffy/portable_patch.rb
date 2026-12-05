module Diffy
  class PortablePatch
    class Error < StandardError; end

    class Conflict < Error
      attr_reader :conflicts

      def initialize(conflicts)
        @conflicts = conflicts
        super(conflicts.map(&:message).join("\n"))
      end
    end

    class Region
      attr_reader :old_start, :old_end, :new_start, :new_end

      def initialize(old_start, old_end, new_start, new_end)
        @old_start = old_start
        @old_end = old_end
        @new_start = new_start
        @new_end = new_end
      end
    end
    class Block
      attr_reader :old_start, :old_end, :new_start, :new_end,
                  :old_lines, :new_lines, :changed_old_offsets,
                  :context_old_offsets, :region_range

      def initialize(old_start, old_end, new_start, new_end, old_lines,
                     new_lines, changed_old_offsets, context_old_offsets,
                     region_range)
        @old_start = old_start
        @old_end = old_end
        @new_start = new_start
        @new_end = new_end
        @old_lines = old_lines
        @new_lines = new_lines
        @changed_old_offsets = changed_old_offsets
        @context_old_offsets = context_old_offsets
        @region_range = region_range
      end

      def old_bytes
        old_lines.join
      end

      def new_bytes
        new_lines.join
      end

      def unchanged_count
        context_old_offsets.length
      end

      def old_line_numbers
        (old_start...old_end).to_a
      end

      def published_unchanged_line_numbers
        context_old_offsets.map { |offset| old_start + offset }
      end

      def changed_line_numbers
        changed_old_offsets.map { |offset| old_start + offset }
      end

      def to_h
        {
          'old_start' => old_start,
          'old_end' => old_end,
          'new_start' => new_start,
          'new_end' => new_end,
          'old_lines' => old_lines,
          'new_lines' => new_lines,
          'changed_old_offsets' => changed_old_offsets,
          'context_old_offsets' => context_old_offsets,
          'old_line_numbers' => old_line_numbers,
          'published_unchanged_line_numbers' =>
            published_unchanged_line_numbers,
        }
      end
    end

    class ConflictInfo
      attr_reader :old_start, :old_end, :old_lines, :reason, :candidates,
                  :copy_index

      def initialize(old_start:, old_end:, old_lines:, reason:, candidates:,
                     copy_index: nil)
        @old_start = old_start
        @old_end = old_end
        @old_lines = old_lines
        @reason = reason
        @candidates = candidates
        @copy_index = copy_index
      end

      def message
        positions = candidates.map do |candidate|
          "copy #{candidate[:copy_index]} at #{candidate[:positions].inspect}"
        end
        "change at original lines #{old_start}...#{old_end} cannot be " \
          "located safely (#{reason}); #{positions.join(', ')}"
      end

      def to_h
        {
          'old_start' => old_start,
          'old_end' => old_end,
          'old_lines' => old_lines,
          'reason' => reason,
          'candidates' => candidates,
        }
      end
    end

    Entry = Struct.new(:cost, :blocks) do
      def key
        [cost, blocks.length, blocks.map { |block| [block.old_start, block.old_end] }]
      end
    end

    attr_reader :old_text, :new_text, :approved_context, :copies,
                :blocks, :conflicts, :regions

    def initialize(old_text, new_text, approved_context: [], copies: nil,
                   verify_copies: true)
      @old_text = old_text.to_s
      @new_text = new_text.to_s
      @old_lines = self.class.raw_lines(@old_text)
      @new_lines = self.class.raw_lines(@new_text)
      @approved_context = normalize_context(approved_context)
      @copies = (copies || [@old_text]).map { |copy| self.class.raw_lines(copy.to_s) }
      @verify_copies = verify_copies
      @regions = build_regions
      @changed_old = Array.new(@old_lines.length, false)
      @regions.each do |region|
        (region.old_start...region.old_end).each { |index| @changed_old[index] = true }
      end
      build!
    end

    def self.raw_lines(text)
      text.to_s.each_line.to_a
    end

    def complete?
      conflicts.empty? && !blocks.empty? || (conflicts.empty? && @new_lines == @old_lines)
    end

    def to_h
      {
        'format' => 'diffy-portable-patch/1',
        'complete' => complete?,
        'blocks' => blocks.map(&:to_h),
        'published_unchanged_count' => published_unchanged_count,
        'published_unchanged_line_numbers' =>
          blocks.flat_map(&:published_unchanged_line_numbers),
        'conflicts' => conflicts.map(&:to_h),
      }
    end
    alias sheet to_h

    def published_unchanged_count
      blocks.sum(&:unchanged_count)
    end

    def to_json(*args)
      require 'json'
      to_h.to_json(*args)
    end

    def verify(copies)
      checks = Array(copies).map { |copy| verify_one(copy.to_s) }
      ok = checks.all? { |check| check[:ok] }
      { ok: ok, copies: checks, conflicts: checks.flat_map { |check| check[:conflicts] } }
    end

    def verify!(copies)
      result = verify(copies)
      raise Conflict, result[:conflicts] unless result[:ok]
      result
    end

    def apply(copy)
      check = verify_one(copy.to_s)
      raise Conflict, check[:conflicts] unless check[:ok]
      check[:text]
    end

    private

    def normalize_context(context)
      Array(context).map { |entry| resolve_context_line(entry.to_s.b) }
    end

    def resolve_context_line(bytes)
      return bytes if @old_lines.any? { |old_line| old_line.b == bytes }

      alternate = bytes.end_with?("\n") ? bytes[0...-1] : bytes + "\n"
      return alternate if @old_lines.any? { |old_line| old_line.b == alternate }

      bytes
    end

    def binary_lines(lines)
      lines.map(&:b)
    end

    def approved_line?(line)
      approved_context.include?(line.b)
    end

    def unchanged_old?(index)
      index >= 0 && index < @old_lines.length && !@changed_old[index]
    end

    def build!
      @blocks = []
      @conflicts = []
      if @regions.empty?
        if @verify_copies && @copies.any?
          check = verify_one(@copies.first.join)
          @conflicts = check[:conflicts]
        end
        return
      end

      entry = solve
      if entry
        @blocks = entry.blocks.sort_by { |block| [block.old_start, block.old_end] }
        if @verify_copies && !@copies.empty?
          checks = @copies.map { |lines| verify_lines(lines) }
          checks.each do |check|
            @conflicts.concat(check[:conflicts])
          end
        end
      else
        @conflicts = diagnose_conflicts
      end
    end

    def solve
      cached = {}
      group_options = lambda do |first, last|
        cached[[first, last]] ||= options_for_group(first, last)
      end

      dp = Array.new(@regions.length + 1) { {} }
      dp[0][0] = Entry.new(0, [])

      (0...@regions.length).each do |first|
        dp[first].each do |previous_end, entry|
          next unless entry

          (first...@regions.length).each do |last|
            options = group_options.call(first, last)
            options.each do |option|
              next if option[:start] < previous_end

              candidate = Entry.new(
                entry.cost + option[:context_count],
                entry.blocks + [option[:block]]
              )
              bucket = dp[last + 1]
              current = bucket[option[:end]]
              if current.nil? || (candidate.key <=> current.key) < 0
                bucket[option[:end]] = candidate
              end
            end
          end
        end
      end

      final = dp[@regions.length].values.min do |left, right|
        left.key <=> right.key
      end
      final
    end

    def options_for_group(first, last)
      base_start = @regions[first].old_start
      base_end = @regions[last].old_end
      return [] if base_end < base_start

      interior = (base_start...base_end).select { |index| unchanged_old?(index) }
      return [] unless interior.all? { |index| approved_line?(@old_lines[index]) }

      left_boundary = first.zero? ? 0 : @regions[first - 1].old_end
      right_boundary =
        last + 1 < @regions.length ? @regions[last + 1].old_start : @old_lines.length

      left_run = 0
      index = base_start - 1
      while index >= left_boundary && unchanged_old?(index) &&
            approved_line?(@old_lines[index])
        left_run += 1
        index -= 1
      end

      right_run = 0
      index = base_end
      while index < right_boundary && unchanged_old?(index) &&
            approved_line?(@old_lines[index])
        right_run += 1
        index += 1
      end

      if unique_in_all_copies?(@old_lines[base_start...base_end])
        return [base_option_build(first, last, base_start, base_end, 0, 0)]
      end

      max_extra = left_run + right_run
      (1..max_extra).each do |extra|
        options = []
        low = [0, extra - right_run].max
        high = [left_run, extra].min
        (low..high).each do |left|
          right = extra - left
          start = base_start - left
          finish = base_end + right
          next if finish <= start

          sequence = @old_lines[start...finish]
          next unless unique_in_all_copies?(sequence)

          options << base_option_build(first, last, start, finish, left, right)
        end
        return options unless options.empty?
      end

      []
    end

    def base_option_build(first, last, start, finish, left, right)
      new_start = @regions[first].new_start - left
      new_end = @regions[last].new_end + right
      sequence = @old_lines[start...finish]
      changed_offsets = (start...finish).select do |old_index|
        @changed_old[old_index]
      end.map { |old_index| old_index - start }
      context_offsets = (start...finish).select do |old_index|
        unchanged_old?(old_index)
      end.map { |old_index| old_index - start }

      block = Block.new(
        start, finish, new_start, new_end,
        sequence, @new_lines[new_start...new_end],
        changed_offsets, context_offsets, first..last
      )
      {
        start: start,
        end: finish,
        context_count: context_offsets.length,
        block: block,
      }
    end

    def unique_in_all_copies?(sequence)
      return false if sequence.empty?

      @copies.all? { |lines| occurrences(lines, sequence).length == 1 }
    end

    def occurrences(lines, sequence)
      return [] if sequence.empty?

      needle = sequence.map(&:b)
      size = needle.length
      positions = []
      (0..(lines.length - size)).each do |start|
        positions << start if lines[start, size].map(&:b) == needle
      end
      positions
    end

    def boundary_mismatch(original_lines, copy_lines)
      limit = [original_lines.length, copy_lines.length].min
      limit.times do |offset|
        return offset if original_lines[offset].b != copy_lines[offset].b
      end
      return limit if original_lines.length != copy_lines.length
      nil
    end

    def diagnose_conflicts
      @regions.each_with_index.map do |region, index|
        candidate = widest_block_for_region(index)
        reason =
          if candidate.nil?
            :no_approved_anchor
          elsif candidate[:ambiguous]
            :ambiguous
          else
            :no_unique_match
          end
        ConflictInfo.new(
          old_start: region.old_start,
          old_end: region.old_end,
          old_lines: @old_lines[region.old_start...region.old_end],
          reason: reason,
          candidates: candidate ? candidate[:candidates] : []
        )
      end
    end

    def widest_block_for_region(index)
      region = @regions[index]
      base_start = region.old_start
      base_end = region.old_end
      left_boundary = index.zero? ? 0 : @regions[index - 1].old_end
      right_boundary =
        index + 1 < @regions.length ? @regions[index + 1].old_start : @old_lines.length

      left_run = 0
      probe = base_start - 1
      while probe >= left_boundary && unchanged_old?(probe) &&
            approved_line?(@old_lines[probe])
        left_run += 1
        probe -= 1
      end
      right_run = 0
      probe = base_end
      while probe < right_boundary && unchanged_old?(probe) &&
            approved_line?(@old_lines[probe])
        right_run += 1
        probe += 1
      end

      start = base_start - left_run
      finish = base_end + right_run
      sequence = @old_lines[start...finish]
      return nil if sequence.empty?

      candidates = []
      ambiguous = false
      @copies.each_with_index do |lines, copy_index|
        positions = occurrences(lines, sequence)
        ambiguous ||= positions.length > 1
        candidates << { copy_index: copy_index, positions: positions }
      end
      {
        ambiguous: ambiguous,
        candidates: candidates,
        start: start,
        end: finish,
      }
    end

    def verify_one(copy_text)
      verify_lines(self.class.raw_lines(copy_text))
    end

    def verify_lines(copy_lines)
      conflicts = []
      matches = []
      @blocks.each do |block|
        positions = occurrences(copy_lines, block.old_lines)
        if positions.length != 1
          conflicts << ConflictInfo.new(
            old_start: block.old_start,
            old_end: block.old_end,
            old_lines: block.old_lines,
            reason: positions.empty? ? :original_line_mismatch : :ambiguous,
            candidates: [{ copy_index: 0, positions: positions }]
          )
          next
        end
        matches << [block, positions.first]
      end
      return { ok: false, conflicts: conflicts, text: nil } unless conflicts.empty?

      header_length = 0
      unless matches.empty?
        header_length = matches.first[1] - matches.first[0].old_start
        if header_length < 0 || matches.any? { |block, position| position - block.old_start != header_length }
          conflicts << ConflictInfo.new(
            old_start: matches.first[0].old_start,
            old_end: matches.first[0].old_end,
            old_lines: matches.first[0].old_lines,
            reason: :header_changed_target,
            candidates: matches.map { |block, position| {
              copy_index: 0,
              positions: [position],
              expected: block.old_start + header_length,
            } }
          )
          return { ok: false, conflicts: conflicts, text: nil }
        end
      end

      previous_end = 0
      matches.sort_by { |block, position| position }.each do |block, position|
        if position < previous_end
          conflicts << ConflictInfo.new(
            old_start: block.old_start,
            old_end: block.old_end,
            old_lines: block.old_lines,
            reason: :overlapping_blocks,
            candidates: [{ copy_index: 0, positions: [position] }]
          )
        end
        previous_end = position + block.old_lines.length
      end
      unless conflicts.empty?
        return { ok: false, conflicts: conflicts, text: nil }
      end

      if header_length > copy_lines.length
        conflicts << ConflictInfo.new(
          old_start: 0,
          old_end: 0,
          old_lines: [],
          reason: :header_changed_target,
          candidates: []
        )
        return { ok: false, conflicts: conflicts, text: nil }
      end

      header = copy_lines[0...header_length]
      body = copy_lines[header_length..-1] || []

      if matches.empty?
        positions = occurrences(copy_lines, @old_lines)
        if positions.length != 1
          conflicts << ConflictInfo.new(
            old_start: 0,
            old_end: @old_lines.length,
            old_lines: @old_lines,
            reason: positions.empty? ? :original_line_mismatch : :ambiguous,
            candidates: [{ copy_index: 0, positions: positions }],
          )
        elsif positions.first + @old_lines.length != copy_lines.length
          extra = positions.first + @old_lines.length
          conflicts << ConflictInfo.new(
            old_start: [extra, @old_lines.length - 1].min,
            old_end: [extra, @old_lines.length - 1].min + 1,
            old_lines: [@old_lines[[extra, @old_lines.length - 1].min]],
            reason: :original_line_mismatch,
            candidates: [],
          )
        end
        return {
          ok: conflicts.empty?,
          conflicts: conflicts,
          header_lines: positions.empty? ? [] : copy_lines[0...positions.first],
          header_length: positions.empty? ? 0 : positions.first,
          positions: [],
          text: (conflicts.empty? ? copy_lines.join : nil),
        }
      end

      ordered = matches.sort_by { |block, position| position }
      prefix_mismatch = boundary_mismatch(
        @old_lines[0...ordered.first[0].old_start],
        body[0...(ordered.first[1] - header_length)]
      )
      unless prefix_mismatch.nil?
        conflicts << ConflictInfo.new(
          old_start: prefix_mismatch,
          old_end: prefix_mismatch + 1,
          old_lines: [@old_lines[prefix_mismatch]],
          reason: :original_line_mismatch,
          candidates: []
        )
      end

      last_block, last_position = ordered.last
      original_tail_start = last_block.old_end
      copy_tail_start = last_position + last_block.old_lines.length
      suffix_mismatch = boundary_mismatch(
        @old_lines[original_tail_start..-1] || [],
        copy_lines[copy_tail_start..-1] || []
      )
      unless suffix_mismatch.nil?
        line_number = original_tail_start + suffix_mismatch
        line_number = original_tail_start if line_number >= @old_lines.length
        conflicts << ConflictInfo.new(
          old_start: line_number,
          old_end: line_number + 1,
          old_lines: [@old_lines[line_number]],
          reason: :original_line_mismatch,
          candidates: []
        )
      end

      unless conflicts.empty?
        return { ok: false, conflicts: conflicts, text: nil }
      end

      rebuilt = []
      cursor = 0
      matches.sort_by { |block, position| position }.each do |block, position|
        offset = position - header_length
        rebuilt.concat(body[cursor...offset]) if offset > cursor
        rebuilt.concat(block.new_lines)
        cursor = offset + block.old_lines.length
      end
      rebuilt.concat(body[cursor..-1] || [])

      if rebuilt.map(&:b) != @new_lines.map(&:b)
        conflicts << ConflictInfo.new(
          old_start: 0,
          old_end: @old_lines.length,
          old_lines: @old_lines,
          reason: :reread_mismatch,
          candidates: []
        )
      end

      result_lines = header + rebuilt
      {
        ok: conflicts.empty?,
        conflicts: conflicts,
        header_lines: header,
        header_length: header_length,
        positions: matches.sort_by { |block, position| position }.map do |block, position|
          { old_start: block.old_start, copy_start: position }
        end,
        text: result_lines.join,
      }
    end

    def build_regions
      operations = myers_operations(binary_lines(@old_lines), binary_lines(@new_lines))
      regions = []
      old_position = 0
      new_position = 0
      index = 0
      while index < operations.length
        if operations[index] == :equal
          old_position += 1
          new_position += 1
          index += 1
          next
        end

        old_start = old_position
        new_start = new_position
        while index < operations.length && operations[index] != :equal
          if operations[index] == :delete
            old_position += 1
          else
            new_position += 1
          end
          index += 1
        end
        regions << Region.new(old_start, old_position, new_start, new_position)
      end
      regions
    end

    def myers_operations(old_lines, new_lines)
      n = old_lines.length
      m = new_lines.length
      return Array.new(n, :delete) + Array.new(m, :insert) if n.zero? || m.zero?

      frontier = { 1 => 0 }
      trace = []
      final_distance = nil

      (0..(n + m)).each do |distance|
        (-distance..distance).step(2) do |diagonal|
          if diagonal == -distance ||
             (diagonal != distance &&
              frontier.fetch(diagonal - 1, -2) < frontier.fetch(diagonal + 1, -2))
            x = frontier.fetch(diagonal + 1, 0)
          else
            x = frontier.fetch(diagonal - 1, 0) + 1
          end
          y = x - diagonal
          while x < n && y < m && old_lines[x] == new_lines[y]
            x += 1
            y += 1
          end
          frontier[diagonal] = x
          if x >= n && y >= m
            final_distance = distance
            break
          end
        end
        trace << frontier.dup
        break if final_distance
      end

      backtrack_operations(trace, n, m)
    end

    def backtrack_operations(trace, old_length, new_length)
      x = old_length
      y = new_length
      operations = []
      (trace.length - 1).downto(0) do |distance|
        frontier = trace[distance]
        diagonal = x - y
        if diagonal == -distance ||
           (diagonal != distance &&
            frontier.fetch(diagonal - 1, -2) < frontier.fetch(diagonal + 1, -2))
          previous_diagonal = diagonal + 1
        else
          previous_diagonal = diagonal - 1
        end
        previous_x = frontier.fetch(previous_diagonal, 0)
        previous_y = previous_x - previous_diagonal
        while x > previous_x && y > previous_y
          operations << :equal
          x -= 1
          y -= 1
        end
        if distance > 0
          if x == previous_x
            operations << :insert
            y -= 1
          else
            operations << :delete
            x -= 1
          end
        end
      end
      operations.reverse
    end
  end

  PortableDiff = PortablePatch

  class Diff
    def portable_patch(approved_context: [], copies: nil, verify_copies: true)
      PortablePatch.new(
        string1, string2,
        approved_context: approved_context,
        copies: copies,
        verify_copies: verify_copies
      )
    end
  end
end
