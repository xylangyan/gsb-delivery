module Diffy
  # Builds a per-record (material) change report on top of the physical line
  # diff produced by Diffy::Diff.
  #
  # Records are described by the caller as document-ordered spans of physical
  # line numbers (1-based, inclusive) together with a record id.  Records with
  # the same id on the left and right are treated as the same business entity;
  # identity is never inferred from repeated description text.
  class RecordDiff
    include Enumerable

    # A single record span on one side of the comparison.
    Record = Struct.new(:id, :start_line, :end_line) do
      def range
        start_line..end_line
      end
    end

    # The business-level description of a record that actually changed.  The
    # physical diff lines stay available in +physical_lines+ so the low-level
    # line differences can still be reviewed, including the
    # "\ No newline at end of file" marker.
    Change = Struct.new(
      :id,
      :left_record,
      :right_record,
      :left_changed_lines,
      :right_changed_lines,
      :left_missing_newline,
      :right_missing_newline,
      :physical_lines
    ) do
      def changed?
        !left_changed_lines.empty? ||
          !right_changed_lines.empty? ||
          left_missing_newline ||
          right_missing_newline
      end

      def left_range
        left_record && left_record.range
      end

      def right_range
        right_record && right_record.range
      end
    end

    # +left_records+ and +right_records+ are ordered arrays of spans.  Each
    # span may be a hash with +:id+, +:start_line+ and +:end_line+ keys, or any
    # object responding to those three methods.  Remaining options are passed
    # through to Diffy::Diff.
    def initialize(left, right, left_records:, right_records:, **options)
      @left_records = left_records.map { |span| build_record(span) }
      @right_records = right_records.map { |span| build_record(span) }
      @physical_diff = Diffy::Diff.new(left, right, options)
      @changes = build_changes
    end

    attr_reader :physical_diff, :left_records, :right_records

    # Only records that genuinely changed are returned, in document order.
    def changes
      @changes.select(&:changed?)
    end

    def each
      return enum_for(:each) unless block_given?
      changes.each { |change| yield change }
    end

    private

    def build_record(span)
      if span.is_a?(Hash)
        Record.new(span[:id], span[:start_line], span[:end_line])
      else
        Record.new(span.id, span.start_line, span.end_line)
      end
    end

    def build_changes
      buckets = Hash.new { |hash, id| hash[id] = new_bucket(id) }
      old_number = nil
      new_number = nil
      in_hunk = false
      previous_prefix = nil
      previous_old_line = nil
      previous_new_line = nil

      physical_lines.each do |line|
        if hunk = parse_hunk(line)
          in_hunk = true
          old_number = hunk[:old_start]
          new_number = hunk[:new_start]
          previous_prefix = nil
          next
        end
        next unless in_hunk

        prefix = line[0]
        case prefix
        when ' '
          previous_old_line = old_number
          previous_new_line = new_number
          old_number += 1
          new_number += 1
        when '-'
          assign_content(buckets, line, :left, old_number)
          previous_old_line = old_number
          old_number += 1
        when '+'
          assign_content(buckets, line, :right, new_number)
          previous_new_line = new_number
          new_number += 1
        when '\\'
          assign_marker(
            buckets, line, previous_prefix,
            previous_old_line, previous_new_line
          )
        end
        previous_prefix = prefix
      end

      buckets.values.map { |bucket| finalize_bucket(bucket) }.sort_by do |change|
        [
          change.left_record&.start_line || Float::INFINITY,
          change.right_record&.start_line || Float::INFINITY
        ]
      end
    end

    def new_bucket(id)
      {
        :id => id,
        :left_changed_lines => [],
        :right_changed_lines => [],
        :left_missing_newline => false,
        :right_missing_newline => false,
        :physical_lines => []
      }
    end

    def assign_content(buckets, line, side, line_number)
      records = side == :left ? @left_records : @right_records
      record = record_for(records, line_number)
      return unless record

      bucket = buckets[record.id]
      bucket[side == :left ? :left_changed_lines : :right_changed_lines] << line_number
      bucket[:physical_lines] << line
    end

    def assign_marker(buckets, line, previous_prefix, old_line, new_line)
      sides =
        case previous_prefix
        when '-' then [[:left, old_line]]
        when '+' then [[:right, new_line]]
        else [[:left, old_line], [:right, new_line]]
        end

      sides.each do |side, line_number|
        next if line_number.nil?
        records = side == :left ? @left_records : @right_records
        record = record_for(records, line_number)
        next unless record

        bucket = buckets[record.id]
        bucket[:left_missing_newline] = true if side == :left
        bucket[:right_missing_newline] = true if side == :right
        bucket[:physical_lines] << line unless bucket[:physical_lines].last == line
      end
    end

    def finalize_bucket(bucket)
      id = bucket[:id]
      Change.new(
        id,
        @left_records.find { |record| record.id == id },
        @right_records.find { |record| record.id == id },
        bucket[:left_changed_lines],
        bucket[:right_changed_lines],
        bucket[:left_missing_newline],
        bucket[:right_missing_newline],
        bucket[:physical_lines]
      )
    end

    # Spans are ordered and non-overlapping, so end_line values are monotonic.
    def record_for(records, line_number)
      record = records.bsearch { |candidate| line_number <= candidate.end_line }
      record if record && line_number >= record.start_line
    end

    # Raw unified diff lines, hunk headers and the "\ No newline at end of
    # file" marker included, each terminated with a newline.
    def physical_lines
      @physical_diff.diff.split("\n").map { |line| line + "\n" }
    end

    def parse_hunk(line)
      match = /\A@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.match(line)
      return unless match
      { :old_start => match[1].to_i, :new_start => match[2].to_i }
    end
  end
end
