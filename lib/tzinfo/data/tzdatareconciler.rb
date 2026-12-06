require 'date'
require 'fileutils'
require 'stringio'
require 'tmpdir'
require_relative 'tzdataparser'

module TZInfo
  module Data

    # Compiles two revisions of tzdata source files (small sets of Zone and
    # Rule lines) with the same TZDataParser used to build the TZInfo::Data
    # modules, then reconciles the result over a half-open UTC window
    # [from_utc, to_utc).
    #
    # Each reconciled segment carries the offsets and abbreviation in effect
    # on each side together with the source Zone line (and Rule line where a
    # seasonal rule applies). Observance handoffs additionally record the time
    # reference (u, s or w) and the offsets used to convert the local until
    # time to UTC, including any rules that were discarded because the
    # observance boundary took precedence.
    #
    # @private
    class TZDataReconciler

      # The result for one side of a segment.
      Side = Struct.new(:revision, :base_utc_offset, :std_offset,
        :observed_utc_offset, :abbreviation,
        :zone_file, :zone_line, :rule_file, :rule_line,
        :time_reference, :conversion_utc_offset, :conversion_std_offset,
        :suppressed_rules) do

        # The source location of the rule that defines the seasonal
        # adjustment, or nil if a fixed adjustment (the Zone line) applies.
        def rule_source
          rule_file ? "#{rule_file}:#{rule_line}" : nil
        end

        # The source location of the Zone line that defines the standard
        # offset.
        def zone_source
          "#{zone_file}:#{zone_line}"
        end
      end

      # A half-open UTC interval [start_utc, end_utc) on which neither side
      # changes offset.
      Segment = Struct.new(:start_utc, :end_utc, :left, :right) do

        # The fields whose values differ between the two sides. The observed
        # (wall clock) offset is reported separately via #clock_changed?.
        def differences
          result = []
          result << :base_utc_offset if left.base_utc_offset != right.base_utc_offset
          result << :std_offset if left.std_offset != right.std_offset
          result << :abbreviation if left.abbreviation != right.abbreviation
          result
        end

        # True if the wall clock (the observed offset from UTC) differs.
        def clock_changed?
          left.observed_utc_offset != right.observed_utc_offset
        end

        # True if the two sides report identical values for the segment.
        def identical?
          differences.empty? && !clock_changed?
        end
      end

      # Evidence that a rule was discarded by an observance handoff.
      SuppressedRule = Struct.new(:revision, :zone_file, :zone_line,
        :rule_file, :rule_line, :would_have_switched_at_utc, :saved_offset)

      def initialize(left_dir, right_dir, options = {})
        @left_dir = left_dir
        @right_dir = right_dir
        @left_label = options[:left_label] || File.basename(left_dir)
        @right_label = options[:right_label] || File.basename(right_dir)
        @min_year = options[:min_year] || TZDataParser::DEFAULT_MIN_YEAR
        @max_year = options[:max_year] || (Time.now.year + TZDataParser::DEFAULT_FUTURE_YEARS)
        @verbose = options.fetch(:verbose, false)
        @parsers = {}
      end

      # Compiles both revisions. If output_dir is given, ordinary TZInfo data
      # modules are written beneath it in left and right subdirectories.
      def compile(output_dir = nil)
        @parsers[:left] = compile_revision(:left, @left_dir, output_dir)
        @parsers[:right] = compile_revision(:right, @right_dir, output_dir)
        self
      end

      # Returns the TZDataParser used for the named revision (:left or
      # :right).
      def parser(side)
        @parsers[side] || raise("The #{side} revision has not been compiled yet")
      end

      # Reconciles a single zone over the half-open UTC window
      # [from_utc, to_utc). Times may be Integers (seconds since 1970-01-01
      # 00:00:00 UTC), Time or DateTime instances.
      def reconcile(zone_identifier, from_utc, to_utc)
        from = to_timestamp(from_utc)
        to = to_timestamp(to_utc)
        raise 'The UTC window must be half open with from earlier than to' unless from < to

        left_zone = zone(:left, zone_identifier)
        right_zone = zone(:right, zone_identifier)

        boundaries = [from, to]
        boundaries.concat(transition_boundaries(left_zone, from, to))
        boundaries.concat(transition_boundaries(right_zone, from, to))
        boundaries.sort!
        boundaries.uniq!

        segments = []
        boundaries.each_cons(2) do |start_time, end_time|
          left = build_side(@left_label, left_zone, start_time)
          right = build_side(@right_label, right_zone, start_time)
          segments << Segment.new(start_time, end_time, left, right)
        end

        Report.new(zone_identifier, from, to, segments,
          suppressed_rule_evidence(left_zone, right_zone))
      end

      # Converts a Time, DateTime or Integer UTC value to an Integer number of
      # seconds since 1970-01-01 00:00:00 UTC.
      def self.to_timestamp(value)
        case value
          when Integer
            value
          when Time
            value.to_i
          when DateTime
            ((value - DateTime.new(1970, 1, 1)) * 86400).to_i
          else
            raise ArgumentError, "Unsupported UTC time: #{value.inspect}"
        end
      end

      # Formats a UTC timestamp (Integer seconds) for inclusion in a report.
      def self.format_timestamp(timestamp)
        Time.at(timestamp).utc.strftime('%Y-%m-%d %H:%M:%S UTC')
      end

      # Formats an offset in seconds as +HH:MM(:SS), always with a sign.
      def self.format_offset(seconds)
        sign = seconds < 0 ? '-' : '+'
        absolute = seconds.abs
        hours, remainder = absolute.divmod(3600)
        minutes, secs = remainder.divmod(60)
        result = "#{sign}#{hours.to_s.rjust(2, '0')}:#{minutes.to_s.rjust(2, '0')}"
        result << ":#{secs.to_s.rjust(2, '0')}" if secs != 0
        result
      end

      # Renders a reconciliation report as plain text.
      def self.render_text(report)
        lines = []
        lines << "Reconciliation for #{report.zone_identifier}"
        lines << "UTC window: [#{format_timestamp(report.from_utc)}, #{format_timestamp(report.to_utc)})"
        lines << ''

        report.segments.each do |segment|
          lines << "[#{format_timestamp(segment.start_utc)}, #{format_timestamp(segment.end_utc)})"
          lines << render_side('  left ', segment.left)
          lines << render_side('  right', segment.right)

          if segment.identical?
            lines << '  result: identical (wall clock unchanged)'
          else
            lines << "  differences: #{segment.differences.join(', ')}"
            if segment.clock_changed?
              lines << "  result: wall clock changed (#{format_offset(segment.left.observed_utc_offset)} -> #{format_offset(segment.right.observed_utc_offset)})"
            else
              lines << "  result: wall clock unchanged (observed offset #{format_offset(segment.left.observed_utc_offset)} on both sides)"
            end
          end
          lines << ''
        end

        unless report.suppressed_rules.empty?
          lines << 'Rules discarded by observance handoffs:'
          report.suppressed_rules.each do |rule|
            lines << "  #{rule.revision}: #{rule.rule_file}:#{rule.rule_line} would switch at #{format_timestamp(rule.would_have_switched_at_utc)} to save #{format_offset(rule.saved_offset)}, blocked by Zone line #{rule.zone_file}:#{rule.zone_line}"
          end
          lines << ''
        end

        lines.join("\n")
      end

      # Command line entry point: left_dir right_dir zone from_utc to_utc
      # [--output DIR] [--label-left L] [--label-right L]. Times are parsed
      # as UTC, either 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM:SS'.
      def self.run(argv)
        options = {}
        args = []
        index = 0
        while index < argv.length
          arg = argv[index]
          if arg == '--output'
            options[:output] = argv[index + 1]
            index += 2
          elsif arg == '--label-left'
            options[:left_label] = argv[index + 1]
            index += 2
          elsif arg == '--label-right'
            options[:right_label] = argv[index + 1]
            index += 2
          else
            args << arg
            index += 1
          end
        end

        raise ArgumentError, 'Usage: tzdata_reconcile LEFT_DIR RIGHT_DIR ZONE FROM_UTC TO_UTC [--output DIR]' unless args.length == 5

        reconciler = new(args[0], args[1], options)
        reconciler.compile(options[:output])
        report = reconciler.reconcile(args[2], parse_cli_time(args[3]), parse_cli_time(args[4]))
        puts render_text(report)
        report
      end

      private

        def self.parse_cli_time(spec)
          if spec =~ /\A(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}):(\d{2}))?\z/
            Time.utc($1.to_i, $2.to_i, $3.to_i, ($4 || '0').to_i, ($5 || '0').to_i, ($6 || '0').to_i)
          else
            raise ArgumentError, "Invalid UTC time: #{spec}"
          end
        end

        def to_timestamp(value)
          self.class.to_timestamp(value)
        end

        def compile_revision(side, input_dir, output_dir)
          target = output_dir ? File.join(output_dir, side.to_s) : nil
          cleanup = false

          unless target
            target = Dir.mktmpdir
            cleanup = true
          end
          FileUtils.mkdir_p(target)

          parser = TZDataParser.new(input_dir, target)
          parser.min_year = @min_year
          parser.max_year = @max_year
          parser.generate_countries = false

          silence_output { parser.execute }
          parser
        ensure
          FileUtils.remove_entry(target) if cleanup && target && File.directory?(target)
        end

        def silence_output
          if @verbose
            yield
          else
            original_stdout = $stdout
            begin
              $stdout = StringIO.new
              yield
            ensure
              $stdout = original_stdout
            end
          end
        end

        def zone(side, zone_identifier)
          found = parser(side).zones[zone_identifier] ||
            raise("Zone #{zone_identifier} not found in the #{side} revision")
          unless found.kind_of?(TZDataZone)
            raise("#{zone_identifier} is a Link in the #{side} revision; reconciliation only supports Zone definitions")
          end
          found
        end

        def transition_boundaries(zone, from, to)
          zone.compiled_transitions.collect do |transition|
            time = transition.timestamp_value
            time if time && time > from && time < to
          end.compact
        end

        def build_side(revision, zone, at_time)
          transition = zone.transition_for_utc(at_time)
          handoff = zone.handoffs.find {|entry| entry.timestamp_value == at_time}

          suppressed = handoff ? handoff.suppressed_rule_sources : []

          Side.new(
            revision,
            transition.utc_offset,
            transition.std_offset,
            transition.total_offset,
            transition.zone_id,
            transition.zone_source_file,
            transition.zone_source_line,
            transition.rule_source_file,
            transition.rule_source_line,
            handoff ? handoff.time_reference : nil,
            handoff ? handoff.utc_offset : nil,
            handoff ? handoff.std_offset : nil,
            suppressed)
        end

        def suppressed_rule_evidence(left_zone, right_zone)
          result = []
          [[:left, @left_label, left_zone], [:right, @right_label, right_zone]].each do |side, revision, zone|
            zone.handoffs.each do |handoff|
              handoff.suppressed_rule_sources.each do |source|
                result << SuppressedRule.new(
                  revision,
                  handoff.source_file, handoff.source_line,
                  source[:file], source[:line],
                  ((source[:at_utc] - TZDataTransition::EPOCH) * 86400).to_i,
                  source[:save])
              end
            end
          end
          result
        end

        def self.render_side(prefix, side)
          rule = side.rule_source || 'fixed (Zone line)'
          text = "#{prefix}(#{side.revision}): base #{format_offset(side.base_utc_offset)}, " \
            "std #{format_offset(side.std_offset)}, observed #{format_offset(side.observed_utc_offset)}, " \
            "abbr #{side.abbreviation}, zone #{side.zone_source}, rule #{rule}"

          if side.time_reference
            text << ", handoff #{side.time_reference} (converted with utc_offset " \
              "#{format_offset(side.conversion_utc_offset)}, std_offset " \
              "#{format_offset(side.conversion_std_offset)})"
          end

          unless side.suppressed_rules.empty?
            rules = side.suppressed_rules.collect {|rule| "#{rule[:file]}:#{rule[:line]}" }.join(', ')
            text << ", suppressed rules [#{rules}]"
          end

          text
        end

      # The structured result of a reconciliation.
      class Report
        attr_reader :zone_identifier
        attr_reader :from_utc
        attr_reader :to_utc
        attr_reader :segments
        attr_reader :suppressed_rules

        def initialize(zone_identifier, from_utc, to_utc, segments, suppressed_rules)
          @zone_identifier = zone_identifier
          @from_utc = from_utc
          @to_utc = to_utc
          @segments = segments
          @suppressed_rules = suppressed_rules
        end

        # Segments where at least one value differs between the sides.
        def differing_segments
          @segments.reject(&:identical?)
        end

        # Renders the report as plain text.
        def to_text
          TZDataReconciler.render_text(self)
        end
      end
    end
  end
end
