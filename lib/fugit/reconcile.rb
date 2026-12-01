# frozen_string_literal: true

require 'json'

# The gem entry loads the runtime dependencies and defines shared constants
# (e.g. Fugit::MAX_INPUT_LENGTH). Requiring it here keeps
# `require 'fugit/reconcile'` usable on its own; when reconcile is loaded
# from lib/fugit.rb the require is a no-op.
require_relative '../fugit'

module Fugit

  # Local, offline reconciliation of Fugit cron originals against archived
  # collection receipts.
  #
  # Given candidate cron originals, a UTC-fixed query range and a set of
  # receipt segments (each either a complete record table or a partial set
  # of proven claim moments), every candidate is replayed locally with
  # Fugit from a fixed anchor. No scheduler or remote machine is contacted.
  #
  # The reconciliation keeps every candidate that explains all archives:
  #
  # * a partial segment only proves that its listed moments were claimed,
  #   so each listed moment must be a replayed occurrence; unlisted replayed
  #   windows are NOT over-send evidence;
  # * a complete segment is the full record table for its range, so the
  #   replayed occurrence set must equal the archived moment set.
  #
  # Candidates that contradict an archive are excluded and carry one
  # verifiable under-send or over-send moment. When several candidates
  # survive, an optional supplement window yields the earliest instant at
  # which two survivors differ, or a common plaintext schedule with every
  # original rule retained.
  #
  module Reconcile

    SCHEMA = 'fugit-reconcile/1'

    UTC = EtOrbi.get_tzone('UTC')

    BOUNDARY_POLICIES = %w[ half_open inclusive_end fugit_native ].freeze
    DEFAULT_BOUNDARY = 'half_open'

    class Error < StandardError; end
    class SpecError < Error; end
    class ReplayLimitError < Error; end

    module TimeUtil

      extend self

      ZONE_SUFFIX_RE = /(?:[zZ]|[+-]\d{2}:?\d{2})\z/

      WEEKDAYS_CN = %w[ 星期日 星期一 星期二 星期三 星期四 星期五 星期六 ].freeze

      # Parses an input time as a UTC instant. Zone-less strings are assumed
      # to be UTC, because the whole reconciliation frame is UTC-fixed.
      def parse(value)

        return nil if value.nil?

        case value
        when EtOrbi::EoTime
          value.translate(UTC)
        when ::Time
          EtOrbi.make_time(value).translate(UTC)
        when Numeric
          EtOrbi::EoTime.new(value.to_f, UTC)
        when String
          s = value.strip
          unless s.empty? || ZONE_SUFFIX_RE.match?(s)
            s = "#{s.tr(' ', 'T')}Z"
          end
          EtOrbi.parse(s).translate(UTC)
        else
          raise SpecError, "cannot parse time value #{value.inspect}"
        end
      end

      def iso(t)

        t = t.translate(UTC) if t.is_a?(EtOrbi::EoTime)
        t.strftime('%Y-%m-%dT%H:%M:%SZ')
      end

      def weekday_cn(wday)

        WEEKDAYS_CN[wday]
      end

      def next_month_first(t)

        year = t.year
        month = t.month + 1
        if month == 13
          month = 1
          year += 1
        end
        EtOrbi.make(year, month, 1, 0, 0, 0, UTC)
      end

      def days_in_month(t)

        (next_month_first(t) - 24 * 3600).day
      end

      # Human readable, verifiable date facts for a UTC occurrence.
      def facts(t)

        wim_pos, wim_neg = t.wday_in_month
        {
          iso: iso(t),
          weekday: t.wday,
          weekday_cn: weekday_cn(t.wday),
          month_day: t.day,
          days_in_month: days_in_month(t),
          month_end: t.day == days_in_month(t),
          wday_in_month_positive: wim_pos,
          wday_in_month_negative: wim_neg,
          last_weekday_of_month: wim_neg == -1
        }
      end

      def date_phrase(t)

        f = facts(t)
        parts = [ f[:weekday_cn] ]
        if f[:month_end] && f[:last_weekday_of_month]
          parts << '当月最后一天，且正是当月最后一个星期' + f[:weekday_cn][-1]
        elsif f[:month_end]
          parts << '当月最后一天（月末）'
        elsif f[:last_weekday_of_month]
          parts << '当月最后一个' + f[:weekday_cn]
        else
          parts << "当月第 #{f[:month_day]} 日"
        end
        parts.join('，')
      end
    end

    # Accepts string/symbol keyed hashes, including parsed JSON.
    def indifferent(h)

      return h unless h.is_a?(::Hash)

      h.each_with_object({}) { |(k, v), out| out[k.to_sym] = v }
    end

    # Replays a cron over a window with a fixed anchor and an explicit
    # boundary policy.
    #
    # * +half_open+ (default): +[lo, hi)+, start included, end excluded.
    #   The replay is anchored one second before +lo+ so an occurrence
    #   exactly at +lo+ is counted (Fugit's own +next_time+ skips an
    #   occurrence equal to its anchor).
    # * +inclusive_end+: +[lo, hi]+, both boundary instants included.
    # * +fugit_native+: delegates to +Fugit::Cron#within(lo...hi)+, which
    #   excludes an occurrence exactly at +hi+ (strict +<+ comparison) and
    #   skips an occurrence exactly at +lo+ (the equality bump in
    #   +next_time+). Kept for exact parity checks against native windows.
    #
    def window_occurrences(cron, lo, hi, policy = DEFAULT_BOUNDARY, max_occurrences: 200_000)

      lo = TimeUtil.parse(lo) unless lo.is_a?(EtOrbi::EoTime)
      hi = TimeUtil.parse(hi) unless hi.is_a?(EtOrbi::EoTime)

      if policy == 'fugit_native'
        return cron.within(lo...hi).to_a.map { |t| t.translate(UTC) }
      end

      raise SpecError, "unknown boundary policy #{policy.inspect}" \
        unless policy == 'half_open' || policy == 'inclusive_end'

      inclusive_end = policy == 'inclusive_end'

      out = []
      t = cron.next_time(lo - 1)

      while t < lo
        t = cron.next_time(t)
      end

      loop do
        break if t > hi
        break if !inclusive_end && t == hi

        raise ReplayLimitError,
          "replay exceeded #{max_occurrences} occurrences for #{cron.original.inspect}" \
          if out.size >= max_occurrences

        out << t.translate(UTC)
        t = cron.next_time(t)
      end

      out
    end

    # A candidate cron original. The original text is preserved verbatim;
    # a timezone-less expression is replayed with its interpretation zone
    # pinned to UTC, which is the fixed frame required by the entry point.
    # Expressions that already carry a timezone are parsed and replayed
    # normally (their occurrences come back as UTC instants).
    class Candidate

      attr_reader :id, :label, :source, :cron, :parse_error, :utc_pinned

      def initialize(index, attrs)

        @index = index
        @utc_pinned = false

        if attrs.is_a?(::String)
          @source = attrs
          @id = "c#{index + 1}"
          @label = nil
        else
          h = Reconcile.indifferent(attrs)
          @source = h[:source].to_s
          @id = h[:id] || "c#{index + 1}"
          @label = h[:label]
        end

        @cron = Fugit::Cron.parse(@source)

        if @cron.nil?
          @parse_error = 'Fugit 无法解析该 cron 原文'
          return
        end

        pin_utc! if @cron.timezone.nil?
      end

      def valid?; !@cron.nil?; end

      def pin_utc!

        @cron.instance_variable_set(:@timezone, UTC)
        @cron.instance_variable_set(:@zone, 'UTC')
        @utc_pinned = true
      end

      def occurrences(lo, hi, policy)

        Reconcile.window_occurrences(@cron, lo, hi, policy)
      end

      # Reports which date restrictions an occurrence actually satisfies.
      # An occurrence that hits both the day-of-month and day-of-week
      # restrictions is still one window; the two flags explain why.
      def conditions_at(t)

        dom_restricted = !@cron.monthdays.nil?
        dow_restricted = !@cron.weekdays.nil?

        # Fugit's #weekday_match? returns the matched weekday entry (e.g.
        # [1] or [1, -1]) rather than a boolean; coerce for the report.
        dom_hit = dom_restricted && !!@cron.monthday_match?(t)
        dow_hit = dow_restricted && !!@cron.weekday_match?(t)

        matched = []
        matched << 'dom' if dom_hit
        matched << 'dow' if dow_hit

        {
          dom_restricted: dom_restricted,
          dow_restricted: dow_restricted,
          day_and: @cron.respond_to?(:instance_variable_get) &&
                   !!@cron.instance_variable_get(:@day_and),
          dom_hit: dom_hit,
          dow_hit: dow_hit,
          matched_conditions: matched
        }
      end

      def occurrence_detail(t)

        TimeUtil.facts(t).merge(conditions: conditions_at(t))
      end

      def to_h

        {
          id: @id,
          label: @label,
          source: @source,
          valid: valid?,
          parse_error: @parse_error,
          timezone: @cron ? (@cron.timezone&.name || 'UTC') : nil,
          utc_pinned: @utc_pinned,
          day_and: @cron ? !!@cron.instance_variable_get(:@day_and) : nil
        }
      end
    end

    # One archived receipt segment.
    class Segment

      attr_reader :id, :kind, :start, :end, :moments, :boundary_moments

      KINDS = {
        'complete' => 'complete', 'full' => 'complete',
        'complete_receipt' => 'complete', 'complete-receipt' => 'complete',
        'partial' => 'partial', 'partial_receipt' => 'partial',
        'partial-receipt' => 'partial'
      }.freeze

      def initialize(index, attrs)

        h = Reconcile.indifferent(attrs)
        @id = h[:id] || "segment-#{index + 1}"

        raw_kind = (h[:kind] || h[:receipt_kind] || 'partial').to_s
          .downcase.gsub(/\s+/, '_')
        @kind = KINDS.fetch(raw_kind) do
          raise SpecError,
            "segment #{@id}: unknown kind #{raw_kind.inspect} " \
            '(expected "complete" or "partial")'
        end

        @start = TimeUtil.parse(h[:start] || h[:begin] || h[:from])
        @end = TimeUtil.parse(h[:end] || h[:finish] || h[:to])

        raise SpecError, "segment #{@id}: missing start/end" \
          if @start.nil? || @end.nil?
        raise SpecError, "segment #{@id}: start must be before end" \
          unless @start < @end

        raw_moments = Array(h[:moments] || h[:times] || h[:claims] || [])
        @moments = raw_moments.map { |m| TimeUtil.parse(m) }
          .sort_by(&:to_i)
        @moments.uniq! { |t| t.to_i }

        @boundary_moments = @moments.select { |t| t == @start || t == @end }
      end

      def complete?; @kind == 'complete'; end

      def to_h

        {
          id: @id,
          kind: @kind,
          start: TimeUtil.iso(@start),
          end: TimeUtil.iso(@end),
          moments: @moments.map { |t| TimeUtil.iso(t) },
          boundary_moments: @boundary_moments.map { |t| TimeUtil.iso(t) }
        }
      end
    end

    # An additional window used only to break ties between survivors.
    class SupplementWindow

      attr_reader :start, :end

      def initialize(attrs)

        h = Reconcile.indifferent(attrs)
        @start = TimeUtil.parse(h[:start] || h[:begin] || h[:from])
        @end = TimeUtil.parse(h[:end] || h[:finish] || h[:to])

        raise SpecError, 'supplement window: missing start/end' \
          if @start.nil? || @end.nil?
        raise SpecError, 'supplement window: start must be before end' \
          unless @start < @end
      end

      def to_h

        { start: TimeUtil.iso(@start), end: TimeUtil.iso(@end) }
      end
    end

    # The full input specification.
    class Spec

      attr_reader :query_start, :query_end, :boundary,
                  :candidates, :segments, :supplement_windows, :raw

      def initialize(h)

        @raw = Reconcile.indifferent(h)

        q = Reconcile.indifferent(@raw[:query] || @raw[:query_range] || @raw[:range] || {})
        @query_start = TimeUtil.parse(q[:start] || q[:begin] || q[:from])
        @query_end = TimeUtil.parse(q[:end] || q[:finish] || q[:to])

        raise SpecError, 'spec: missing query.start/query.end' \
          if @query_start.nil? || @query_end.nil?
        raise SpecError, 'spec: query start must be before end' \
          unless @query_start < @query_end

        @boundary = (@raw[:boundary] || DEFAULT_BOUNDARY).to_s
        raise SpecError,
          "spec: unknown boundary policy #{@boundary.inspect} " \
          "(expected one of #{BOUNDARY_POLICIES.join(', ')})" \
          unless BOUNDARY_POLICIES.include?(@boundary)

        raw_candidates = Array(@raw[:candidates] || @raw[:rules] || [])
        raise SpecError, 'spec: at least one candidate original is required' \
          if raw_candidates.empty?
        @candidates = raw_candidates.each_with_index
          .map { |c, i| Candidate.new(i, c) }

        raw_segments = Array(@raw[:segments] || @raw[:archives] || @raw[:receipts] || [])
        raise SpecError, 'spec: at least one receipt segment is required' \
          if raw_segments.empty?
        @segments = raw_segments.each_with_index
          .map { |s, i| Segment.new(i, s) }

        raw_supplements = Array(@raw[:supplement_windows] || @raw[:supplements] || [])
        single_supplement = @raw[:supplement] || @raw[:supplement_window]
        raw_supplements << single_supplement if single_supplement
        @supplement_windows = raw_supplements.compact
          .map { |w| SupplementWindow.new(w) }
      end

      def self.from_hash(h); new(h); end
      def self.from_json(s); new(JSON.parse(s)); end
      def self.load(path); from_json(File.read(path)); end
    end

    # Per-candidate reconciliation outcome.
    class Verdict

      attr_reader :candidate, :query_table, :segment_checks,
                  :exclusions, :evidence

      def initialize(candidate)

        @candidate = candidate
        @query_table = []
        @segment_checks = []
        @exclusions = []
        @evidence = nil
      end

      def valid?; @candidate.valid?; end
      def survives?; @candidate.valid? && @exclusions.empty?; end

      def add_exclusion(segment, direction, moments)

        @exclusions << { segment: segment, direction: direction, moments: moments }
      end

      # One headline, re-checkable evidence moment per excluded candidate.
      # The full discrepancy lists remain available in +#segment_checks+.
      def build_evidence!

        return nil if @exclusions.empty?

        event = @exclusions.first
        moment = event[:moments].min_by(&:to_i)

        @evidence = {
          segment_id: event[:segment].id,
          segment_kind: event[:segment].kind,
          direction: event[:direction].to_s,
          moment: TimeUtil.iso(moment),
          fact: TimeUtil.facts(moment),
          condition: event[:direction] == :over_sent ?
                     @candidate.conditions_at(moment) : nil
        }
      end

      def to_h

        {
          candidate: @candidate.to_h,
          status: survives? ? 'survives' : (valid? ? 'excluded' : 'invalid'),
          query_occurrences: @query_table,
          segment_checks: @segment_checks,
          exclusions: @exclusions.map { |e|
            {
              segment_id: e[:segment].id,
              segment_kind: e[:segment].kind,
              direction: e[:direction].to_s,
              moments: e[:moments].map { |m|
                @candidate.occurrence_detail(m) rescue TimeUtil.iso(m)
              }
            }
          },
          evidence: @evidence
        }
      end
    end

    # Tie-break analysis over one supplement window.
    class SupplementAnalysis

      attr_reader :window, :earliest, :distinctions, :agreement,
                  :common_occurrences, :plaintext

      def initialize(window, survivors, boundary)

        @window = window
        @survivors = survivors

        @sets = survivors.map { |v|
          times = Reconcile.window_occurrences(
            v.candidate.cron, window.start, window.end, boundary)
          [ v.candidate.id, v.candidate.source, times ]
        }

        union = @sets.flat_map(&:last)
          .uniq { |t| t.to_i }
          .sort_by(&:to_i)

        @distinctions = union.filter_map { |t| distinction_at(t) }
        @earliest = @distinctions.first
        @agreement = @distinctions.empty?
        @common_occurrences = @agreement ? union.map { |t| TimeUtil.iso(t) } : []
        @plaintext = @agreement ? build_plaintext(union) : nil
      end

      def distinction_at(t)

        firing, not_firing = @sets.partition { |_, _, ts|
          ts.any? { |x| x.to_i == t.to_i }
        }

        return nil if firing.empty? || not_firing.empty?

        pairs = firing.flat_map { |f|
          not_firing.map { |n| [ f[1], n[1] ] }
        }.uniq

        {
          moment: TimeUtil.iso(t),
          fact: TimeUtil.facts(t),
          firing: firing.map { |id, source, _| { id: id, source: source } },
          not_firing: not_firing.map { |id, source, _| { id: id, source: source } },
          rule_pairs: pairs
        }
      end

      def build_plaintext(union)

        win = "#{TimeUtil.iso(@window.start)} 至 #{TimeUtil.iso(@window.end)}"
        lines = union.map { |t| "  - #{TimeUtil.iso(t)}（#{TimeUtil.date_phrase(t)}）" }
        [
          "补查窗 #{win}（UTC，半开区间）内，#{@survivors.size} 条留存规则的重放发生完全一致，" \
          "共同落在 #{union.size} 个采集窗：",
          *lines,
          '按共同发生给出明文：上述时刻即这些规则在补查窗内共同触发的采集窗，核账对同一时刻只计一窗。',
          '各规则原文仍分别保留：',
          *@survivors.map { |v| "  - [#{v.candidate.id}] #{v.candidate.source}" }
        ].join("\n")
      end

      def to_h

        {
          window: @window.to_h,
          survivors: @survivors.map { |v| { id: v.candidate.id, source: v.candidate.source } },
          agreement: @agreement,
          earliest_distinction: @earliest,
          distinctions: @distinctions,
          common_occurrences: @common_occurrences,
          plaintext: @plaintext
        }
      end
    end

    # Full reconciliation report.
    class Report

      attr_reader :spec, :verdicts, :boundary_audit, :supplement_analyses

      def initialize(spec, verdicts, boundary_audit, supplement_analyses)

        @spec = spec
        @verdicts = verdicts
        @boundary_audit = boundary_audit
        @supplement_analyses = supplement_analyses
      end

      def survivors; @verdicts.select(&:survives?); end
      def excluded; @verdicts.reject(&:survives?); end

      def to_h

        {
          schema: SCHEMA,
          timezone: 'UTC',
          boundary_policy: @spec.boundary,
          query: {
            start: TimeUtil.iso(@spec.query_start),
            end: TimeUtil.iso(@spec.query_end)
          },
          candidates: @verdicts.map(&:to_h),
          surviving_configs: survivors.map { |v|
            { id: v.candidate.id, label: v.candidate.label, source: v.candidate.source }
          },
          excluded_configs: excluded.map { |v|
            { id: v.candidate.id, label: v.candidate.label, source: v.candidate.source,
              status: v.valid? ? 'excluded' : 'invalid', evidence: v.evidence }
          },
          boundary_audit: @boundary_audit,
          supplement_windows: @supplement_analyses.map(&:to_h)
        }
      end

      def to_json(*args)

        JSON.pretty_generate(to_h, *args)
      end

      # Chinese, terminal-friendly explanation of the whole核账.
      def render_text

        Renderer.new(self).render
      end
    end

    private

    # Evaluates one candidate against every segment.
    def evaluate(candidate, spec)

      verdict = Verdict.new(candidate)
      return verdict unless candidate.valid?

      query_times = window_occurrences(
        candidate.cron, spec.query_start, spec.query_end, spec.boundary)
      verdict.instance_variable_set(
        :@query_table,
        query_times.map { |t| candidate.occurrence_detail(t) })

      spec.segments.each do |segment|
        predicted = window_occurrences(
          candidate.cron, segment.start, segment.end, spec.boundary)
        predicted_ids = predicted.map(&:to_i)
        archived_ids = segment.moments.map(&:to_i)

        check = {
          segment_id: segment.id,
          kind: segment.kind,
          range: { start: TimeUtil.iso(segment.start), end: TimeUtil.iso(segment.end) },
          archived_moments: segment.moments.map { |t| TimeUtil.iso(t) },
          predicted_moments: predicted.map { |t| TimeUtil.iso(t) },
          matched_moments: segment.moments
            .select { |m| predicted_ids.include?(m.to_i) }
            .map { |m| TimeUtil.iso(m) }
        }

        if segment.complete?
          under_times = segment.moments.reject { |m| predicted_ids.include?(m.to_i) }
          over_times = predicted.reject { |t| archived_ids.include?(t.to_i) }

          check[:under_sent] = under_times.map { |m| candidate.occurrence_detail(m) }
          check[:over_sent] = over_times.map { |t| candidate.occurrence_detail(t) }

          verdict.add_exclusion(segment, :under_sent, under_times) if under_times.any?
          verdict.add_exclusion(segment, :over_sent, over_times) if over_times.any?
        else
          missing_times = segment.moments.reject { |m| predicted_ids.include?(m.to_i) }
          check[:proven_but_missing] = missing_times.map { |m| candidate.occurrence_detail(m) }
          check[:unproven_predicted] = predicted
            .reject { |t| archived_ids.include?(t.to_i) }
            .map { |t| candidate.occurrence_detail(t) }

          verdict.add_exclusion(segment, :under_sent, missing_times) if missing_times.any?
        end

        verdict.segment_checks << check
      end

      verdict.build_evidence!
      verdict
    end

    def boundary_audit(spec, verdicts)

      windows = [
        { id: '__query__', label: '查询范围', start: spec.query_start, end: spec.query_end }
      ]
      spec.segments.each do |s|
        windows << { id: s.id, label: "留档段 #{s.id}", start: s.start, end: s.end }
      end

      edges = []
      windows.each do |w|
        [ [ 'start', w[:start] ], [ 'end', w[:end] ] ].each do |edge_name, instant|
          firing = verdicts.select { |v|
            v.valid? && v.candidate.cron.match?(instant)
          }.map { |v| v.candidate.id }

          edges << {
            window_id: w[:id],
            window_label: w[:label],
            edge: edge_name,
            instant: TimeUtil.iso(instant),
            candidates_firing_at_edge: firing,
            counted: {
              half_open: edge_name == 'start',
              inclusive_end: true,
              fugit_native: false
            },
            note: edge_name == 'start' ?
              '半开 [起,止)：恰在起点的发生计入；fugit_native 因 next_time 等值跳过而不计' :
              '半开 [起,止)：恰在终点的发生不计（与 Fugit within 的严格 < 一致）；inclusive_end 计入'
          }
        end
      end
      edges
    end

    # Entry point: accepts a Spec, a Hash spec, or a JSON string.
    def reconcile(input)

      spec =
        case input
        when Spec then input
        when ::Hash then Spec.from_hash(input)
        when ::String
          if File.file?(input)
            Spec.load(input)
          else
            Spec.from_json(input)
          end
        else
          raise SpecError, "unsupported spec input #{input.class}"
        end

      verdicts = spec.candidates.map { |c| evaluate(c, spec) }
      audit = boundary_audit(spec, verdicts)
      supplements = spec.supplement_windows
        .map { |w| SupplementAnalysis.new(w, verdicts.select(&:survives?), spec.boundary) }

      Report.new(spec, verdicts, audit, supplements)
    end

    module_function(
      :indifferent, :window_occurrences,
      :evaluate, :boundary_audit, :reconcile
    )
  end
end

require_relative 'reconcile/renderer'
