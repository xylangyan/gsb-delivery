#
# Incremental text-change driven editor session for ParseConfig.
#
# ParseConfig.new(path) is the original, whole-file reader and is untouched.
# ParseConfig::Editor is the entry point used by a configuration editor: it
# keeps the current buffer in memory, localizes each text change to the scope
# segment(s) it can affect, re-parses only those segments, and replays the
# segment event stream through the *same* ParseConfig#add /
# ParseConfig#add_to_group machinery the native reader uses.  Consequently a
# candidate that passes is byte-for-byte equivalent (key order, group order,
# types and values) to a complete native re-read of the new text.
#
# The per-line grammar below mirrors ParseConfig#import_config exactly,
# including its quirks (assignment test wins over group-header test, trailing
# comments on assignments are kept as part of the value, quote stripping only
# when the whole value is wrapped, bare flags bind the whole stripped line and
# always land at top level, repeated groups merge in first-seen key order and
# a bare flag over a same-named group replaces the scalar while leaving the
# group order untouched).
#

require 'digest'
require 'tmpdir'
require 'fileutils'

unless defined?(ParseConfig)
  require_relative '../parseconfig'
end

class ParseConfig
  class Editor
    DEFAULT_COMMENTS = ['#', ';'].freeze

    # One line of the buffer after the native-equivalent classification.
    class Entry
      attr_reader :kind, :offset, :source, :name, :value

      # kind is one of :top_assign, :group_assign, :group_header, :bare_flag.
      def initialize(kind:, offset:, source:, name: nil, value: nil)
        @kind = kind
        @offset = offset
        @source = source
        @name = name
        @value = value
      end

      def to_h
        { kind: kind, offset: offset, source: source, name: name, value: value }
      end
    end

    # A binding declaration with its source position, used for impact and
    # diagnostic dependency reporting.
    class Declaration
      attr_reader :lineno, :source_line, :kind, :name, :value, :type, :scope

      def initialize(lineno:, source_line:, kind:, name:, value: nil, type: nil, scope: nil)
        @lineno = lineno
        @source_line = source_line
        @kind = kind
        @name = name
        @value = value
        @type = type
        @scope = scope
      end

      def location
        {
          line: lineno,
          kind: kind,
          scope: scope,
          name: name,
          source: source_line,
          value: value,
          type: type
        }
      end
    end

    # A scope segment: the top-level preamble (lines before the first group
    # header) or the run of lines opened by one [group] header up to the next
    # header.  Repeated headers of the same name produce separate segments that
    # fold into the same model group.
    class SegmentInfo
      attr_reader :uid, :content_id, :label, :scope, :header_line,
                  :start_line, :end_line, :line_count, :reread, :reason

      def initialize(uid:, content_id:, scope:, header_line:, start_line:,
                    end_line:, line_count:, reread:, reason:)
        @uid = uid
        @content_id = content_id
        @scope = scope
        @header_line = header_line
        @start_line = start_line
        @end_line = end_line
        @line_count = line_count
        @reread = reread
        @reason = reason
      end

      def to_h
        {
          uid: uid,
          content_id: content_id,
          scope: scope,
          label: label,
          header_line: header_line,
          start_line: start_line,
          end_line: end_line,
          line_count: line_count,
          reread: reread,
          reason: reason
        }
      end

      def label
        scope ? "[#{scope}]@L#{header_line}" : '<top-level>@L1'
      end
    end

    # A diagnostic produced while folding a candidate.  `lineno` is the actual
    # source line at which the native-style fold rejected the text;
    # `depends_on` points at the earlier declaration that created the
    # conflicting scalar.
    class Diagnostic
      attr_reader :code, :severity, :message, :native_error_class,
                  :native_message, :lineno, :column, :source_line,
                  :name, :conflict_name, :expected_type, :actual_type,
                  :depends_on, :declaration_chain

      def initialize(code:, message:, lineno:, source_line:,
                     native_error_class: 'ArgumentError', native_message: nil,
                     severity: :error, column: 1, name: nil, conflict_name: nil,
                     expected_type: nil, actual_type: nil,
                     depends_on: [], declaration_chain: [])
        @code = code
        @severity = severity
        @message = message
        @native_error_class = native_error_class
        @native_message = native_message || message
        @lineno = lineno
        @column = column
        @source_line = source_line
        @name = name
        @conflict_name = conflict_name
        @expected_type = expected_type
        @actual_type = actual_type
        @depends_on = depends_on
        @declaration_chain = declaration_chain
      end

      def source_location
        { line: lineno, column: column, source: source_line }
      end

      def to_h
        {
          code: code,
          severity: severity,
          message: message,
          native_error_class: native_error_class,
          native_message: native_message,
          source: source_location,
          name: name,
          conflict_name: conflict_name,
          expected_type: expected_type,
          actual_type: actual_type,
          depends_on: depends_on.map(&:location),
          declaration_chain: declaration_chain.map(&:location)
        }
      end
    end

    # Describes one applied text change.  `new_ranges` / `old_ranges` are
    # inclusive 1-based line ranges in the new / previous buffer.
    class Change
      attr_reader :kind, :new_ranges, :old_ranges, :summary

      def initialize(kind:, new_ranges: [], old_ranges: [], summary: nil)
        @kind = kind
        @new_ranges = new_ranges
        @old_ranges = old_ranges
        @summary = summary
      end

      def touches_new_line?(lineno)
        new_ranges.any? { |start_line, end_line| start_line <= lineno && lineno <= end_line }
      end

      def to_h
        { kind: kind, new_ranges: new_ranges, old_ranges: old_ranges, summary: summary }
      end
    end

    # Impact analysis for one update.
    class ChangeReport
      attr_reader :change, :affected_scopes, :declared_changes,
                  :affected_top_level, :affected_group_keys, :shadowed_changes,
                  :effective_changes, :reread_segments, :reused_segments,
                  :read_ledger, :diagnostic_scope

      def initialize(change:, affected_scopes:, declared_changes:,
                     effective_changes:, segment_infos:, read_ledger:,
                     diagnostic_scope: nil)
        @change = change
        @affected_scopes = affected_scopes
        @declared_changes = declared_changes
        @effective_changes = effective_changes
        @reread_segments = segment_infos.select(&:reread)
        @reused_segments = segment_infos.reject(&:reread)
        @read_ledger = read_ledger
        @diagnostic_scope = diagnostic_scope

        @affected_top_level = declared_changes.select { |d| d[:qualifier] == :top }
        @affected_group_keys = Hash.new { |hash, key| hash[key] = [] }
        declared_changes.each do |declaration|
          next unless declaration[:qualifier] == :group
          @affected_group_keys[declaration[:scope]] << declaration
        end
        @shadowed_changes = declared_changes.select { |d| d[:later_declarations].any? }
      end

      def reread_line_count
        read_ledger[:lines_reread]
      end

      def to_h
        {
          change: change.to_h,
          affected_scopes: affected_scopes.map(&:to_h),
          affected_top_level: affected_top_level,
          affected_group_keys: affected_group_keys,
          shadowed_changes: shadowed_changes,
          effective_changes: effective_changes,
          reread_segments: reread_segments.map(&:to_h),
          reused_segments: reused_segments.map(&:to_h),
          read_ledger: read_ledger,
          diagnostic_scope: diagnostic_scope&.to_h
        }
      end
    end

    # The result of one update: either a successful candidate carrying a real
    # ParseConfig model (so all native accessors work) or a rejected candidate
    # carrying a Diagnostic while the previous good snapshot stays available
    # through Editor#last_good / Editor#result_at.
    class UpdateResult
      attr_reader :version, :status, :config, :diagnostic, :report, :change,
                  :lines, :origins, :generated_at

      def initialize(version:, status:, config:, diagnostic:, report:, change:,
                     lines:, origins:)
        @version = version
        @status = status
        @config = config
        @diagnostic = diagnostic
        @report = report
        @change = change
        @lines = lines.dup
        @origins = origins
        @generated_at = Time.now
      end

      def ok?
        @status == :ok
      end

      def error?
        !ok?
      end

      def text
        @lines.join("\n")
      end

      # Native-compatible accessors; return nil for a rejected candidate.
      def [](name)
        @config ? @config[name] : nil
      end

      def params
        @config ? @config.params : {}
      end

      def groups
        @config ? @config.groups : []
      end

      def get_params
        @config ? @config.get_params : []
      end

      def get_groups
        @config ? @config.get_groups : []
      end

      def source_map
        @origins.source_map
      end

      def to_h
        {
          version: version,
          status: status,
          line_count: lines.size,
          diagnostic: diagnostic&.to_h,
          report: report&.to_h,
          source_map: origins.source_map
        }
      end
    end

    # Tracks the last binding line of every qualified key so diagnostics and
    # impact reports can point at exact source positions.
    class OriginMap
      def initialize
        @top = {}
        @top_chain = Hash.new { |hash, key| hash[key] = [] }
        @group_members = {}
        @group_chain = Hash.new { |hash, key| hash[key] = Hash.new { |h, k| h[k] = [] } }
        @group_headers = Hash.new { |hash, key| hash[key] = [] }
      end

      def record_top(declaration)
        @top[declaration.name] = declaration
        @top_chain[declaration.name] << declaration
      end

      def record_group_member(group, declaration)
        @group_members[group] ||= {}
        @group_members[group][declaration.name] = declaration
        @group_chain[group][declaration.name] << declaration
      end

      def record_header(declaration)
        @group_headers[declaration.name] << declaration
      end

      def top_origin(name)
        @top[name]
      end

      def top_chain(name)
        @top_chain[name]
      end

      def group_origin(group, key)
        @group_members[group] && @group_members[group][key]
      end

      def group_chain(group, key)
        @group_chain[group][key]
      end

      def header_declarations(name)
        @group_headers[name]
      end

      def source_map
        {
          top_level: @top.transform_values { |declaration| declaration.location },
          group_members: @group_members.transform_values do |keys|
            keys.transform_values { |declaration| declaration.location }
          end,
          group_headers: @group_headers.transform_values do |declarations|
            declarations.map(&:location)
          end
        }
      end
    end

    # Open an editor session from a complete file.  The file is read exactly
    # once here (the original ParseConfig reader remains available for any
    # whole-file parse via ParseConfig.new(path)).
    def self.for_file(path, separator: '=', comments: DEFAULT_COMMENTS)
      new(File.read(path), separator: separator, comments: comments)
    end

    # Run the original native reader on arbitrary text without touching the
    # session buffer.  Used by tests and the demo for differential checks.
    def self.native_parse(text, separator: '=', comments: DEFAULT_COMMENTS)
      dir = Dir.mktmpdir('parseconfig-editor')
      begin
        path = File.join(dir, 'config.conf')
        File.write(path, text)
        ParseConfig.new(path, separator, comments)
      ensure
        FileUtils.remove_entry(dir) if File.directory?(dir)
      end
    end

    # Order-sensitive equivalence check against a native ParseConfig result.
    # Returns an array of human-readable discrepancies (empty when equivalent).
    def self.discrepancies(result, native)
      issues = []
      unless result.ok?
        issues << "incremental candidate rejected: #{result.diagnostic&.message}"
        return issues
      end

      config = result.config
      issues << "top-level key order #{config.params.keys.inspect} != native #{native.params.keys.inspect}" \
        unless config.params.keys == native.params.keys
      issues << "group order #{config.groups.inspect} != native #{native.groups.inspect}" \
        unless config.groups == native.groups

      native.params.each do |name, native_value|
        incremental_value = config.params[name]
        if incremental_value.class != native_value.class || incremental_value != native_value
          issues << "top key #{name.inspect}: incremental=#{incremental_value.inspect}" \
                    "(#{incremental_value.class}) native=#{native_value.inspect}(#{native_value.class})"
        end

        next unless native_value.is_a?(Hash)

        unless incremental_value.is_a?(Hash)
          issues << "group #{name.inspect}: incremental has #{incremental_value.inspect} " \
                    "(#{incremental_value.class}) instead of a Hash"
          next
        end
        issues << "group #{name.inspect} key order #{incremental_value.keys.inspect} != " \
                  "native #{native_value.keys.inspect}" unless incremental_value.keys == native_value.keys
        native_value.each do |key, native_member|
          incremental_member = incremental_value[key]
          if incremental_member.class != native_member.class || incremental_member != native_member
            issues << "group #{name.inspect}.#{key.inspect}: incremental=#{incremental_member.inspect}" \
                      "(#{incremental_member.class}) native=#{native_member.inspect}(#{native_member.class})"
          end
        end
      end
      issues
    end

    def initialize(text = '', separator: '=', comments: DEFAULT_COMMENTS)
      @separator = separator
      @comments = comments.dup
      @split_pattern = '\s*' + @separator.to_s + '\s*'
      @split_regex = Regexp.new(@split_pattern)

      # Build the header trailing-comment character class through the very same
      # helper the native reader uses, so the grammar cannot drift.
      carrier = ParseConfig.new(nil, @separator, @comments)
      @header_regex = /^\[(.+)\](\s*#{carrier.escaped_comment_regex}+.*)?$/
      @comment_regexes = @comments.map { |comment| Regexp.new("^#{comment}") }
      @cache_namespace = Digest::SHA256.hexdigest([@separator, @comments].inspect)

      @event_cache = {}
      @records = []
      @undo_stack = []
      @redo_stack = []
      @version = 0
      @last_good = nil
      @current = nil
      @lines = self.class.normalize_lines(text)

      change = Change.new(kind: :load,
                          new_ranges: @lines.empty? ? [] : [[1, @lines.size]],
                          summary: 'initial buffer load')
      result = run_pipeline(change)
      @current = result
      @records << result
      @last_good = result if result.ok?
    end

    attr_reader :separator, :comments

    # The current candidate result (UpdateResult).
    def current
      @current
    end
    alias result current

    # Convenience accessors delegating to the current candidate (a rejected
    # candidate yields nil / empty collections; use #last_good for the last
    # successful model).
    def [](name)
      @current ? @current[name] : nil
    end

    def params
      @current ? @current.params : {}
    end

    def groups
      @current ? @current.groups : []
    end

    def get_params
      @current ? @current.get_params : []
    end

    def get_groups
      @current ? @current.get_groups : []
    end

    # Most recent successful parse; stays available when the current candidate
    # carries a diagnostic.
    def last_good
      @last_good
    end

    def version
      @current ? @current.version : 0
    end

    def text
      @lines.join("\n")
    end

    def lines
      @lines.dup
    end

    def diagnostic
      @current&.diagnostic
    end

    def report
      @current&.report
    end

    # Summary of every applied version, including rejected candidates.
    def versions
      @records.map do |record|
        {
          version: record.version,
          status: record.status,
          kind: record.change.kind,
          line_count: record.lines.size,
          diagnostic_code: record.diagnostic&.code,
          diagnostic_line: record.diagnostic&.lineno,
          diagnostic_message: record.diagnostic&.message,
          text_digest: Digest::SHA256.hexdigest(record.text)[0, 12],
          generated_at: record.generated_at
        }
      end
    end

    # Retrieve any stored version result (successful snapshots and rejected
    # candidates alike) for review of versions and source positions.
    def result_at(version_number)
      @records.find { |record| record.version == version_number }
    end
    alias snapshot result_at

    # Replace the whole buffer.  A common-prefix/suffix line diff localizes
    # the change; callers that know the exact edit should prefer the line
    # operations below for precise segment accounting.
    def update_text(new_text)
      new_lines = self.class.normalize_lines(new_text)
      return @current if new_lines == @lines

      hunk = diff_hunk(@lines, new_lines)
      change = Change.new(
        kind: :text,
        new_ranges: [hunk[:new_range]],
        old_ranges: [hunk[:old_range]],
        summary: 'full buffer update'
      )
      commit(new_lines, change)
    end

    # Replace a single 1-based line. `replacement` may be a String (possibly
    # containing newlines) or an Array of line strings.
    def replace_line(lineno, replacement)
      assert_line_number(lineno)
      replacement_lines = normalize_replacement(replacement)
      new_lines = @lines.dup
      new_lines[lineno - 1, 1] = replacement_lines
      new_end = lineno + replacement_lines.size - 1
      new_range = replacement_lines.empty? ? [lineno, lineno - 1] : [lineno, new_end]
      change = Change.new(
        kind: :replace_line,
        new_ranges: [new_range],
        old_ranges: [[lineno, lineno]],
        summary: "replace line #{lineno}"
      )
      commit(new_lines, change)
    end

    # Replace the inclusive 1-based range [start_line, end_line].
    def replace_range(start_line, end_line, replacement)
      assert_range(start_line, end_line)
      replacement_lines = normalize_replacement(replacement)
      new_lines = @lines.dup
      new_lines[start_line - 1, end_line - start_line + 1] = replacement_lines
      if replacement_lines.empty?
        new_range = [start_line, start_line - 1]
      else
        new_range = [start_line, start_line + replacement_lines.size - 1]
      end
      change = Change.new(
        kind: :replace_range,
        new_ranges: [new_range],
        old_ranges: [[start_line, end_line]],
        summary: "replace lines #{start_line}..#{end_line}"
      )
      commit(new_lines, change)
    end

    # Insert `line` before the 1-based `lineno` (use size + 1 to append).
    def insert_line_before(lineno, line)
      insert_at(lineno - 1, [line], :insert_before, "insert before line #{lineno}")
    end

    # Insert `line` after the 1-based `lineno`.
    def insert_line_after(lineno, line)
      assert_line_number(lineno)
      insert_at(lineno, [line], :insert_after, "insert after line #{lineno}")
    end

    def append_line(line)
      insert_at(@lines.size, [line], :append, 'append line')
    end

    def delete_line(lineno)
      delete_range(lineno, lineno)
    end

    def delete_range(start_line, end_line)
      assert_range(start_line, end_line)
      new_lines = @lines[0...(start_line - 1)] + @lines[end_line..]
      new_range = if new_lines.empty?
                     []
                   else
                     anchor = [start_line, new_lines.size].min
                     [[anchor, anchor]]
                   end
      change = Change.new(
        kind: :delete_range,
        new_ranges: new_range,
        old_ranges: [[start_line, end_line]],
        summary: "delete lines #{start_line}..#{end_line}"
      )
      commit(new_lines, change)
    end

    # Revert the last applied edit as a brand-new version (version numbers keep
    # increasing so both the failed and restored results stay reviewable).
    def undo
      return nil if @undo_stack.empty?

      @redo_stack.push(@lines.dup)
      restored = @undo_stack.pop
      hunk = diff_hunk(@lines, restored)
      change = Change.new(
        kind: :undo,
        new_ranges: [hunk[:new_range]],
        old_ranges: [hunk[:old_range]],
        summary: 'undo last change'
      )
      @lines = restored
      result = run_pipeline(change)
      @current = result
      @records << result
      @last_good = result if result.ok?
      result
    end

    def redo
      return nil if @redo_stack.empty?

      @undo_stack.push(@lines.dup)
      redone = @redo_stack.pop
      hunk = diff_hunk(@lines, redone)
      change = Change.new(
        kind: :redo,
        new_ranges: [hunk[:new_range]],
        old_ranges: [hunk[:old_range]],
        summary: 'redo change'
      )
      @lines = redone
      result = run_pipeline(change)
      @current = result
      @records << result
      @last_good = result if result.ok?
      result
    end

    def can_undo?
      !@undo_stack.empty?
    end

    def can_redo?
      !@redo_stack.empty?
    end

    class << self
      def normalize_lines(text)
        return [] if text.nil? || text.empty?

        text.to_s.each_line.map { |line| line.sub(/\r?\n\z/, '') }
      end
    end

    private

    def normalize_replacement(replacement)
      case replacement
      when Array
        replacement.map { |line| line.to_s.sub(/\r?\n\z/, '') }
      else
        self.class.normalize_lines(replacement.to_s)
      end
    end

    def assert_line_number(lineno)
      raise ArgumentError, "line #{lineno} out of range (1..#{@lines.size})" \
        unless lineno.is_a?(Integer) && lineno >= 1 && lineno <= @lines.size
    end

    def assert_range(start_line, end_line)
      assert_line_number(start_line)
      raise ArgumentError, "range #{start_line}..#{end_line} is invalid" \
        unless end_line.is_a?(Integer) && end_line >= start_line && end_line <= @lines.size
    end

    def insert_at(index, lines, kind, summary)
      replacement_lines = normalize_replacement(lines)
      new_lines = @lines.dup
      new_lines.insert(index, *replacement_lines)
      first_line = index + 1
      new_range = [first_line, first_line + replacement_lines.size - 1]
      change = Change.new(kind: kind, new_ranges: [new_range], old_ranges: [], summary: summary)
      commit(new_lines, change)
    end

    def commit(new_lines, change)
      @undo_stack.push(@lines.dup)
      @redo_stack.clear
      @lines = new_lines
      result = run_pipeline(change)
      @current = result
      @records << result
      result
    end

    # Prefix/suffix line diff.  Editor edits almost always share a long common
    # prefix and suffix; the middle is the localized hunk.  Returns ranges in
    # 1-based inclusive coordinates; an empty hunk is [p, p - 1].
    def diff_hunk(old_lines, new_lines)
      prefix = 0
      prefix_limit = [old_lines.size, new_lines.size].min
      prefix += 1 while prefix < prefix_limit && old_lines[prefix] == new_lines[prefix]

      suffix = 0
      suffix_limit = [old_lines.size - prefix, new_lines.size - prefix].min
      suffix += 1 while suffix < suffix_limit &&
                        old_lines[old_lines.size - 1 - suffix] == new_lines[new_lines.size - 1 - suffix]

      old_start = prefix + 1
      old_end = old_lines.size - suffix
      new_start = prefix + 1
      new_end = new_lines.size - suffix

      {
        prefix: prefix,
        suffix: suffix,
        old_range: old_end < old_start ? [old_start, old_start - 1] : [old_start, old_end],
        new_range: new_end < new_start ? [new_start, new_start - 1] : [new_start, new_end]
      }
    end

    # ---- Native-equivalent line classification --------------------------------

    def clean_line(line, index)
      cleaned = line.to_s.strip
      if index.zero?
        begin
          bom = "\xef\xbb\xbf".force_encoding('UTF-8')
          if cleaned.include?(bom)
            cleaned = cleaned.dup
            cleaned.delete!(bom)
          end
        rescue NoMethodError
          # Older Ruby without force_encoding support; matches native rescue.
        end
      end
      cleaned
    end

    def comment_line?(line)
      @comment_regexes.any? { |regex| regex.match?(line) }
    end

    def parse_quoted_value(value)
      if value =~ /^['"](.*)['"]$/
        Regexp.last_match(1)
      else
        value
      end
    end

    # Full classification of one buffer line, mirroring import_config's
    # precedence: strip/BOM -> comment -> assignment -> group header -> bare
    # word -> ignored.
    def classify(line, index)
      text = clean_line(line, index)
      return { kind: :blank } if text.empty?
      return { kind: :comment } if comment_line?(text)

      if @split_regex.match?(text)
        param, raw_value = text.split(@split_regex, 2)
        name = param.to_s.chomp.strip
        value = raw_value.to_s.chomp.strip
        return { kind: :assignment, name: name, value: parse_quoted_value(value) }
      end

      match = @header_regex.match(text)
      return { kind: :header, name: match[1] } if match

      return { kind: :bare_flag, name: text.chomp.strip } if /\w+/.match?(text)

      { kind: :ignored }
    end

    def header_line?(line, index)
      classification = classify(line, index)
      classification[:kind] == :header
    end

    # ---- Segment construction + memoized segment entries ----------------------

    def build_raw_segments(lines)
      raw_segments = []
      current = { scope: nil, start_idx: 0, raw_lines: [] }

      lines.each_with_index do |line, index|
        classification = classify(line, index)
        if classification[:kind] == :header
          raw_segments << current unless current[:raw_lines].empty?
          current = { scope: classification[:name], start_idx: index, raw_lines: [line] }
        else
          current[:raw_lines] << line
        end
      end
      raw_segments << current unless lines.empty? || current[:raw_lines].empty?
      raw_segments
    end

    def cache_key(raw_lines)
      Digest::SHA256.hexdigest(@cache_namespace + '|' + raw_lines.join("\n"))
    end

    def entries_for_segment(raw_segment)
      scope = raw_segment[:scope]
      raw_segment[:raw_lines].each_with_index.map do |line, offset|
        classification = classify(line, raw_segment[:start_idx] + offset)
        case classification[:kind]
        when :assignment
          Entry.new(
            kind: scope.nil? ? :top_assign : :group_assign,
            offset: offset, source: line,
            name: classification[:name], value: classification[:value]
          )
        when :header
          Entry.new(kind: :group_header, offset: offset, source: line,
                     name: classification[:name])
        when :bare_flag
          Entry.new(kind: :bare_flag, offset: offset, source: line,
                     name: classification[:name])
        end
      end.compact
    end

    def build_segments(lines)
      build_raw_segments(lines).each_with_index.map do |raw_segment, ordinal|
        raw_lines = raw_segment[:raw_lines]
        content_id = cache_key(raw_lines)
        cached_entries = @event_cache[content_id]

        if cached_entries
          entries = cached_entries
          reread = false
          reason = :cache_reused
        else
          entries = entries_for_segment(raw_segment)
          @event_cache[content_id] = entries
          reread = true
          reason = :reparsed
        end

        start_line = raw_segment[:start_idx] + 1
        Segment.new(
          uid: "segment-#{ordinal + 1}",
          content_id: content_id[0, 10],
          scope: raw_segment[:scope],
          header_line: raw_segment[:scope] ? start_line : nil,
          start_line: start_line,
          end_line: start_line + raw_lines.size - 1,
          lines: raw_lines,
          entries: entries,
          reread: reread,
          reason: reason
        )
      end
    end

    # Internal segment view (the public SegmentInfo is derived via #info).
    class Segment
      attr_reader :uid, :content_id, :scope, :header_line, :start_line,
                  :end_line, :lines, :entries, :reread, :reason

      def initialize(uid:, content_id:, scope:, header_line:, start_line:,
                     end_line:, lines:, entries:, reread:, reason:)
        @uid = uid
        @content_id = content_id
        @scope = scope
        @header_line = header_line
        @start_line = start_line
        @end_line = end_line
        @lines = lines
        @entries = entries
        @reread = reread
        @reason = reason
      end

      def line_count
        @lines.size
      end

      def label
        @scope ? "[#{@scope}]@L#{@header_line}" : '<top-level>@L1'
      end

      def info
        SegmentInfo.new(
          uid: uid, content_id: content_id, scope: scope,
          header_line: header_line, start_line: start_line, end_line: end_line,
          line_count: line_count, reread: reread, reason: reason
        )
      end
    end

    # ---- Fold: replay entries through the real ParseConfig model --------------

    def run_pipeline(change)
      segments = build_segments(@lines)
      config = ParseConfig.new(nil, @separator, @comments)
      origins = OriginMap.new
      diagnostic = nil
      failed_segment = nil

      segments.each do |segment|
        break if diagnostic

        segment.entries.each do |entry|
          lineno = segment.start_line + entry.offset
          begin
            apply_entry(config, origins, segment, entry, lineno)
          rescue StandardError => error
            diagnostic = build_diagnostic(error, segment, entry, lineno, config, origins)
            failed_segment = segment
            break
          end
        end
      end

      report = build_report(change, segments, diagnostic, diagnostic ? nil : config,
                            origins, failed_segment)
      result = UpdateResult.new(
        version: next_version,
        status: diagnostic ? :error : :ok,
        config: diagnostic ? nil : config,
        diagnostic: diagnostic,
        report: report,
        change: change,
        lines: @lines,
        origins: origins
      )
      @last_good = result if result.ok? && (@last_good.nil? || result.version > @last_good.version)
      result
    end

    def next_version
      @version += 1
    end

    def current_source_line(lineno)
      @lines[lineno - 1].to_s
    end

    def apply_entry(config, origins, segment, entry, lineno)
      source_line = current_source_line(lineno)
      case entry.kind
      when :group_header
        config.add(entry.name, {})
        declaration = Declaration.new(
          lineno: lineno, source_line: source_line, kind: :group_header,
          name: entry.name, type: 'Hash'
        )
        origins.record_header(declaration)
        origins.record_top(declaration)
      when :top_assign
        config.add(entry.name, entry.value)
        origins.record_top(Declaration.new(
          lineno: lineno, source_line: source_line, kind: :assignment,
          name: entry.name, value: entry.value, type: entry.value.class.name
        ))
      when :bare_flag
        config.add(entry.name, true)
        origins.record_top(Declaration.new(
          lineno: lineno, source_line: source_line, kind: :bare_flag,
          name: entry.name, value: true, type: 'TrueClass'
        ))
      when :group_assign
        config.add_to_group(segment.scope, entry.name, entry.value)
        origins.record_group_member(segment.scope, Declaration.new(
          lineno: lineno, source_line: source_line, kind: :group_assignment,
          scope: segment.scope, name: entry.name,
          value: entry.value, type: entry.value.class.name
        ))
      end
    end

    def build_diagnostic(error, segment, entry, lineno, config, origins)
      if entry.kind == :group_assign
        conflict_name = segment.scope
      else
        conflict_name = entry.name
      end

      blocking_value = begin
        config.params[conflict_name]
      rescue StandardError
        nil
      end
      dependency = origins.top_origin(conflict_name)
      chain = origins.top_chain(conflict_name)

      code = if error.is_a?(ArgumentError) && error.message.to_s.include?('already exists, and is of different type')
               :type_conflict
             else
               :native_parse_error
             end

      Diagnostic.new(
        code: code,
        message: error.message.to_s,
        native_error_class: error.class.name,
        native_message: error.message.to_s,
        lineno: lineno,
        column: token_column(entry, lineno),
        source_line: current_source_line(lineno),
        name: entry.name,
        conflict_name: conflict_name,
        expected_type: entry.kind == :group_header ? 'Hash' : nil,
        actual_type: blocking_value.class.name,
        depends_on: dependency ? [dependency] : [],
        declaration_chain: chain
      )
    end

    def token_column(entry, lineno)
      line = current_source_line(lineno)
      position = case entry.kind
                 when :group_header then line.index('[')
                 else line.index(entry.name.to_s)
                 end
      (position || 0) + 1
    end

    # ---- Impact report ---------------------------------------------------------

    def build_report(change, segments, diagnostic, config, origins, failed_segment = nil)
      segment_infos = segments.map(&:info)

      declared_changes = []
      segments.each do |segment|
        segment.entries.each do |entry|
          lineno = segment.start_line + entry.offset
          next unless change.touches_new_line?(lineno)

          declared_changes << binding_descriptor(segment, entry, lineno, config, origins)
        end
      end

      affected_scopes = segments.select do |segment|
        segment.reread || change.new_ranges.any? do |start_line, end_line|
          start_line <= segment.end_line && end_line >= segment.start_line
        end
      end.map(&:info)

      read_ledger = {
        total_lines: @lines.size,
        segments_total: segments.size,
        segments_reread: segment_infos.count(&:reread),
        segments_reused: segment_infos.reject(&:reread).size,
        lines_reread: segment_infos.select(&:reread).sum(&:line_count),
        lines_reused: segment_infos.reject(&:reread).sum(&:line_count)
      }

      effective_changes = config ? diff_models(@last_good&.config, config) : []

      ChangeReport.new(
        change: change,
        affected_scopes: affected_scopes,
        declared_changes: declared_changes,
        effective_changes: effective_changes,
        segment_infos: segment_infos,
        read_ledger: read_ledger,
        diagnostic_scope: failed_segment&.info
      )
    end

    def binding_descriptor(segment, entry, lineno, config, origins)
      qualifier = entry.kind == :group_assign ? :group : :top
      chain = if qualifier == :group
                origins.group_chain(segment.scope, entry.name)
              else
                origins.top_chain(entry.name)
              end
      later = chain.select { |declaration| declaration.lineno > lineno }
      winner = chain.last

      effective_value = nil
      effective_type = nil
      if config
        effective_value = if qualifier == :group
                            group = config.params[segment.scope]
                            group.is_a?(Hash) ? group[entry.name] : nil
                          else
                            config.params[entry.name]
                          end
        effective_type = effective_value.class.name
      end

      {
        qualifier: qualifier,
        kind: entry.kind,
        scope: segment.scope,
        segment_label: segment.label,
        segment_uid: segment.uid,
        line: lineno,
        column: token_column(entry, lineno),
        source: current_source_line(lineno),
        key: entry.name,
        declared_value: entry.kind == :bare_flag ? true : entry.value,
        declared_type: entry.kind == :bare_flag ? 'TrueClass' : entry.value.class.name,
        effective_value: effective_value,
        effective_type: effective_type,
        effective_line: winner&.lineno,
        effective_kind: winner&.kind,
        later_declarations: later.map(&:location),
        shadowed_by: later.map(&:location)
      }
    end

    # Order-sensitive model diff against the previous successful snapshot.
    def diff_models(before, after)
      return [] if before.nil? || after.nil?

      changes = []
      union_top_keys = before.params.keys | after.params.keys
      union_top_keys.each do |name|
        before_value = before.params[name]
        after_value = after.params[name]
        unless before.params.key?(name)
          changes << { path: ['top', name], kind: :key_added, before: nil, after: after_value,
                       after_type: after_value.class.name }
          next
        end
        unless after.params.key?(name)
          changes << { path: ['top', name], kind: :key_removed, before: before_value, after: nil,
                       before_type: before_value.class.name }
          next
        end
        if before_value.class != after_value.class
          changes << { path: ['top', name], kind: :type_changed, before: before_value, after: after_value,
                       before_type: before_value.class.name, after_type: after_value.class.name }
        elsif before_value.is_a?(Hash) && after_value.is_a?(Hash)
          diff_group_members(name, before_value, after_value, changes)
        elsif before_value != after_value
          changes << { path: ['top', name], kind: :value_changed, before: before_value, after: after_value }
        end
      end

      if before.params.keys != after.params.keys
        changes << { path: ['top'], kind: :key_order_changed,
                     before: before.params.keys.dup, after: after.params.keys.dup }
      end
      if before.groups != after.groups
        changes << { path: ['groups'], kind: :group_order_changed,
                     before: before.groups.dup, after: after.groups.dup }
      end
      changes
    end

    def diff_group_members(group_name, before_group, after_group, changes)
      (before_group.keys | after_group.keys).each do |key|
        before_value = before_group[key]
        after_value = after_group[key]
        unless before_group.key?(key)
          changes << { path: ['group', group_name, key], kind: :key_added, before: nil, after: after_value }
          next
        end
        unless after_group.key?(key)
          changes << { path: ['group', group_name, key], kind: :key_removed, before: before_value, after: nil }
          next
        end
        if before_value.class != after_value.class || before_value != after_value
          changes << { path: ['group', group_name, key], kind: :value_changed,
                       before: before_value, after: after_value,
                       before_type: before_value.class.name, after_type: after_value.class.name }
        end
      end
      if before_group.keys != after_group.keys
        changes << { path: ['group', group_name], kind: :key_order_changed,
                     before: before_group.keys.dup, after: after_group.keys.dup }
      end
    end
  end
end

# Convenience entry point for editor integrations:
#
#   session = ParseConfig.editor(buffer_text)
#   session.replace_line(line_number, new_line)
#   session.current.params   # order-preserving model (or nil config on error)
#   session.diagnostic      # actual error line + earlier dependency
#
# The original whole-file reader ParseConfig.new(path) is unaffected.
class ParseConfig
  def self.editor(text = '', separator: '=', comments: Editor::DEFAULT_COMMENTS)
    Editor.new(text, separator: separator, comments: comments)
  end
end
