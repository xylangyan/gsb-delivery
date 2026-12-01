# frozen_string_literal: true

require 'date'

module Fugit
  module Nat

    # A narrow, opt-in entry point that merges several natural language
    # schedules into as few plain cron expressions as possible.
    #
    # The merge only accepts rules that share a timezone, share their
    # date conditions, and have their seconds fixed to 0. Hours and
    # minutes must be explicit finite lists. Every accepted time point
    # is emitted exactly once, and each merged cron is a rectangle of
    # explicit hour and minute lists.
    #
    #   Fugit::Nat.merge([ 'every day at 18:00', 'every day at 18:30' ])
    #     # => [ Fugit::Cron '0,30 18 * * *' ]
    #
    class Merge

      MERGE_OPTION_KEYS = %w[
        merge multi strict do_parse on_error raise verify date dates year
        ids id source_ids source_id validate calendar check ].freeze

      class Problem

        attr_reader :source_id, :source, :reason

        def initialize(source_id, source, reason)
          @source_id = source_id
          @source = source
          @reason = reason
        end

        def to_s
          "[#{@source_id}] #{@source.inspect}: #{@reason}"
        end

        alias id source_id
        alias input source
        alias message reason
      end

      class Error < ArgumentError

        attr_reader :problems

        def initialize(problems)
          @problems = problems
          super(
            "cannot merge natural language schedules:\n" +
            problems.collect { |pr| "  #{pr}" }.join("\n"))
        end
      end

      class VerifyError < ArgumentError

        attr_reader :reports

        def initialize(reports)
          @reports = reports
          super(
            "merged schedules fail native expansion verification:\n" +
            reports.collect { |r|
              "  #{r[:key].inspect}: missing=#{r[:missing].inspect}, " +
              "duplicate=#{r[:duplicate].inspect}, extra=#{r[:extra].inspect}"
            }.join("\n"))
        end
      end

      module Provenance

        def merge_points; @merge_points; end
        def merge_point_sources; @merge_point_sources; end
        def merge_source_ids; @merge_source_ids; end
        def merge_sources; @merge_sources; end
        def merge_group_key; @merge_group_key; end
        def merge_natural_s; @merge_natural_s; end
        alias to_nat_s merge_natural_s

        def points; merge_points; end
        def point_sources; merge_point_sources; end
        def source_ids; merge_source_ids; end
        def source_texts; merge_sources; end
        def sources; merge_sources; end
        alias ids merge_source_ids

        def to_merge_h
          {
            cron: self,
            cron_s: to_cron_s,
            nat_s: merge_natural_s,
            points: merge_points,
            point_sources: merge_point_sources,
            source_ids: merge_source_ids,
            sources: merge_sources }
        end
      end

      class Result < ::Array
        attr_reader :source_texts, :problems, :groups

        def initialize(entries=[], source_texts: {}, problems: [], groups: [])
          super(entries)
          @source_texts = source_texts
          @problems = problems
          @groups = groups
        end

        def crons; to_a; end
        def entries; to_a; end
        def errors; @problems; end

        def to_a; ::Array.new(self); end

        def inspect
          to_cron_s.inspect
        end
        alias to_s inspect

        def details
          entries.collect(&:to_merge_h)
        end
        alias to_details details

        def to_h
          entries.each_with_object({}) { |cron, h|
            h[cron.to_cron_s] = {
              points: cron.merge_points,
              point_sources: cron.merge_point_sources,
              source_ids: cron.merge_source_ids,
              sources: cron.merge_sources } }
        end

        def to_cron_s; entries.collect(&:to_cron_s); end
        alias cron_s to_cron_s

        def covered_points
          entries.each_with_object({}) { |cron, h| h[cron.to_cron_s] = cron.merge_points }
        end

        def covered_sources
          entries.each_with_object({}) { |cron, h| h[cron.to_cron_s] = cron.merge_source_ids }
        end

        def verify(opts={})
          ::Fugit::Nat::Merge::Verifier.new(self, opts).reports
        end

        def verify!(opts={})
          ::Fugit::Nat::Merge::Verifier.new(self, opts).verify!
          self
        end
      end

      def self.merge(sources, opts={})
        new(sources, opts).result
      end
      class << self
        alias call merge
      end

      def self.merge_schedules(sources, opts={})
        merge(sources, opts)
      end

      def self.do_merge(sources, opts={})
        new(sources, opts.merge(raise: true, do_parse: true)).result
      end
      class << self
        alias do_parse do_merge
      end

      MergeResult = ::Fugit::Nat::Merge::Result
      Merger = ::Fugit::Nat::Merge
      NaturalMerge = ::Fugit::Nat::Merge

      def initialize(sources, opts={})

        @opts = opts || {}

        unless @opts.keys.collect(&:to_s).all? { |k|
          MERGE_OPTION_KEYS.include?(k)
        }
          fail ArgumentError.new(
            'unknown merge option(s): ' +
            (@opts.keys.collect(&:to_s) - MERGE_OPTION_KEYS).inspect)
        end

        @sources = normalize_sources(sources)
        @problems = []
        @source_texts = {}
        @groups = {}
      end

      def result

        @sources.each { |id, source| ingest(id, source) }

        entries = sorted_entries

        result = Result.new(
          entries,
          source_texts: @source_texts,
          problems: @problems,
          groups: ordered_groups)

        fail Error.new(@problems) if @problems.any? && raise_on_error?

        result.verify!(@opts) if @opts[:verify] || @opts[:validate] ||
          @opts[:calendar] || @opts[:check]

        result
      end

      protected

      def sorted_entries

        ordered_groups.collect_concat { |group|
          entries_for(group).sort_by { |cron| entry_sort_key(cron) } }
      end

      def raise_on_error?

        return true if @opts[:do_parse]
        return !!@opts[:raise] if @opts.has_key?(:raise)
        return true if @opts[:strict]

        !@opts[:on_error].to_s.match(/\A(collect|ignore|report)\z/)
      end

      def normalize_sources(sources)

        pairs =
          case sources
          when ::Hash
            sources.to_a
          when ::Array
            normalize_array(sources)
          else
            [ [ 1, sources ] ]
          end

        ids = @opts[:ids] || @opts[:source_ids] ||
          (@opts.has_key?(:id) ? [ @opts[:id] ] : nil) ||
          (@opts.has_key?(:source_id) ? [ @opts[:source_id] ] : nil)

        if ids
          unless ids.length == pairs.length
            fail ArgumentError.new(
              "expected #{pairs.length} source id(s), got #{ids.length}")
          end
          pairs = pairs.each_with_index.collect { |(_, s), i| [ ids[i], s ] }
        end

        pairs
      end

      def normalize_array(sources)

        if sources.all? { |s| s.is_a?(::Array) && s.length == 2 }
          return sources.collect { |id, s| [ id, s ] }
        end

        if sources.all? { |s| s.is_a?(::Hash) }
          return sources.each_with_index.collect { |s, i|
            [
              s[:id] || s[:source_id] || s[:index] || (i + 1),
              s[:text] || s[:nat] || s[:source] || s[:cron] || s ] }
        end

        sources.each_with_index.collect { |s, i| [ i + 1, s ] }
      end

      def ingest(source_id, source)

        @source_texts[source_id] = source

        crons = parse_source(source_id, source)

        reasons = crons.collect { |cron| rejection_reason(cron) }.compact

        if reasons.any?
          reasons.uniq.each do |reason|
            @problems << Problem.new(source_id, source, reason)
          end
          return
        end

        crons.each { |cron| add_cron(source_id, source, cron) }
      end

      def parse_source(source_id, source)

        return [ source ] if source.is_a?(::Fugit::Cron)

        unless source.is_a?(::String)
          @problems << Problem.new(
            source_id, source,
            "expected a natural language string or a Fugit::Cron")
          return []
        end

        opts = @opts.reject { |k, _| MERGE_OPTION_KEYS.include?(k.to_s) }
        opts[:multi] = true

        r = ::Fugit::Nat.parse(source, opts)

        if r.nil?
          @problems << Problem.new(
            source_id, source,
            "could not parse as a natural language cron")
          return []
        end

        r.is_a?(::Array) ? r : [ r ]

      rescue ::Fugit::Nat::Merge::Error => err

        err.problems.each do |problem|
          @problems << Problem.new(source_id, source, problem.reason)
        end
        []

      rescue => err

        @problems << Problem.new(
          source_id, source, "#{err.class}: #{err.message}")
        []
      end

      def rejection_reason(cron)

        unless cron.is_a?(::Fugit::Cron)
          return "expected a Fugit::Cron, got #{cron.class}"
        end

        unless cron.seconds == [ 0 ]
          return 'seconds must be fixed to 0, got ' +
            "#{cron.seconds.inspect}"
        end

        if cron.hours.nil? || cron.hours.empty?
          return 'hours must be an explicit finite list, got ' +
            "#{cron.hours.inspect}"
        end

        if cron.minutes.nil? || cron.minutes.empty?
          return 'minutes must be an explicit finite list, got ' +
            "#{cron.minutes.inspect}"
        end

        if (bad = cron.hours.reject { |h| h.is_a?(Integer) && h.between?(0, 23) }).any?
          return "invalid hour(s) #{bad.inspect}"
        end

        if (bad = cron.minutes.reject { |m| m.is_a?(Integer) && m.between?(0, 59) }).any?
          return "invalid minute(s) #{bad.inspect}"
        end

        nil
      end

      def add_cron(source_id, source, cron)

        key = date_key(cron)

        group = (@groups[key] ||= {
          key: key,
          source_id: nil,
          date_cron: cron,
          points: {},
          source_ids: [] })

        group[:source_ids] << source_id unless group[:source_ids].include?(source_id)

        if group[:source_id].nil? ||
          ([ source_id.to_s, cron.to_cron_s ] <=>
            [ group[:source_id].to_s, group[:date_cron].to_cron_s ]) < 0
          group[:source_id] = source_id
          group[:date_cron] = cron
        end

        cron.hours.each do |h|
          cron.minutes.each do |m|
            (group[:points][[ h, m ]] ||= []) << source_id
          end
        end
      end

      def date_key(cron)

        [
          cron.timezone ? cron.timezone.name : nil,
          canonical(cron.monthdays),
          canonical(cron.months),
          canonical(cron.weekdays),
          !cron.instance_variable_get(:@day_and).nil? ]
      end

      def canonical(o)

        return o unless o.is_a?(::Array)

        o.collect { |e| canonical(e) }.sort_by(&:inspect)
      end

      def ordered_groups

        @groups.values.sort_by { |g| group_sort_key(g) }
      end

      def group_sort_key(group)

        tz, monthdays, months, weekdays, day_and = group[:key]

        [
          tz.to_s,
          canonical_list(weekdays),
          canonical_list(monthdays),
          canonical_list(months),
          day_and ? 1 : 0 ]
      end

      def canonical_list(o)

        return [] if o.nil?
        return o.collect { |e| canonical_list(e) } if o.is_a?(::Array)

        [ o ]
      end

      def entry_sort_key(cron)

        points = cron.merge_points

        [
          points.collect(&:first).min,
          points.collect(&:last).min,
          cron.hours,
          cron.minutes,
          cron.to_cron_s ]
      end

      def entries_for(group)

        points = group[:points].keys.sort

        Partition.new(points).partition.collect { |rect|

          hours = rect.collect(&:first).uniq.sort
          minutes = rect.collect(&:last).uniq.sort

          point_sources = rect.each_with_object({}) { |pt, h|
            h[pt] = group[:points][pt].uniq.sort_by(&:to_s) }
          source_ids = point_sources.values.flatten.uniq.sort_by(&:to_s)

          cron_s = rectangle_cron_s(group[:date_cron], hours, minutes)

          cron = ::Fugit::Cron.parse(cron_s)

          unless cron
            fail ArgumentError.new(
              "cannot parse merged cron #{cron_s.inspect}")
          end

          cron.instance_variable_set(:@merge_natural_s, cron_s)
          cron.instance_variable_set(:@merge_points, rect)
          cron.instance_variable_set(:@merge_point_sources, point_sources)
          cron.instance_variable_set(:@merge_source_ids, source_ids)
          cron.instance_variable_set(:@merge_sources, source_map(source_ids))
          cron.instance_variable_set(:@merge_group_key, group[:key])
          cron.extend(Provenance)

          cron
        }
      end

      def source_map(source_ids)

        source_ids.each_with_object({}) { |id, h|
          h[id] = @source_texts[id] }
      end

      def rectangle_cron_s(cron, hours, minutes)

        fields = cron.to_cron_s.split(/[ \t]+/)
        tz = nil

        if fields.length == 6
          tz = fields.pop
        elsif fields.length != 5
          fail ArgumentError.new(
            "cannot derive date fields from #{cron.to_cron_s.inspect}")
        end

        _min, _hou, dom, mon, dow = fields

        s = [
          minutes.join(','), hours.join(','), dom, mon, dow ].join(' ')

        s = "#{s} #{tz}" if tz

        s
      end

      # Splits a finite set of [ hour, minute ] points into a minimum
      # number of rectangles (explicit hour list x explicit minute list).
      # Sub-rectangles of the input are allowed; they never emit an extra
      # point. Exhaustive search with memoization, exact for the bounded
      # point sets this entry point accepts.
      #
      class Partition

        def initialize(points)

          @points = points.collect { |h, m| [ h.to_i, m.to_i ] }.uniq.sort
          @index = {}
          @points.each_with_index { |p, i| @index[p] = i }
          @memo = {}
        end

        def partition

          return [] if @points.empty?

          solve((1 << @points.length) - 1).collect { |mask|
            (0...@points.length)
              .select { |i| (mask >> i) & 1 == 1 }
              .collect { |i| @points[i] } }
        end

        protected

        def solve(mask)

          return [] if mask == 0
          return @memo[mask] if @memo.has_key?(mask)

          low = (mask & -mask)
          h0, m0 = @points[low.to_s(2).length - 1]
          pivot_mask = 1 << @index[[ h0, m0 ]]

          best = nil

          candidates(pivot_mask, h0, m0, mask).each do |rect|

            next unless (rect & mask) == rect

            tail = solve(mask ^ rect)
            next unless tail

            cand = [ rect ] + tail

            best = cand if best.nil? || compare(cand, best) < 0

            break if best.length == 1
          end

          @memo[mask] = best
        end

        def compare(a, b)

          return -1 if a.length < b.length
          return 1 if a.length > b.length

          ka = a.collect { |r| key(r) }.sort
          kb = b.collect { |r| key(r) }.sort

          ka <=> kb
        end

        def key(mask)

          pts = points_in(mask)

          [
            pts.collect(&:first).min,
            pts.collect(&:last).min,
            pts.collect(&:first).uniq.sort,
            pts.collect(&:last).uniq.sort ]
        end

        def points_in(mask)

          (0...@points.length)
            .select { |i| (mask >> i) & 1 == 1 }
            .collect { |i| @points[i] }
        end

        # Every rectangle that contains the pivot point and only uses
        # points of `mask`. Larger rectangles come first.
        #
        def candidates(pivot_mask, h0, m0, mask)

          pts = points_in(mask)

          rows = {}
          pts.each { |h, m| (rows[h] ||= []) << m }

          other_hours = rows.keys.sort.reject { |h| h == h0 }

          collected = {}

          each_hour_subset(rows, other_hours, 0, rows[h0].sort, [ h0 ], m0) do |hours, allowed|

            each_minute_subset(allowed, m0) do |minutes|

              rect = pivot_mask

              hours.each do |h|
                minutes.each do |m|
                  i = @index[[ h, m ]]
                  rect |= (1 << i) if i
                end
              end

              collected[rect] = true if (rect & ~mask) == 0
            end
          end

          collected.keys.sort_by { |r| [ -popcount(r), r ] }
        end

        def each_hour_subset(rows, hours, i, allowed, chosen, pivot_minute, &block)

          if i >= hours.length
            block.call(chosen, allowed)
            return
          end

          h = hours[i]
          narrowed = allowed & rows[h]

          if narrowed.include?(pivot_minute)
            each_hour_subset(
              rows, hours, i + 1, narrowed, chosen + [ h ], pivot_minute, &block)
          end

          each_hour_subset(
            rows, hours, i + 1, allowed, chosen, pivot_minute, &block)
        end

        def each_minute_subset(allowed, m0, &block)

          others = allowed.reject { |m| m == m0 }.sort

          (0...(1 << others.length)).each do |bits|

            minutes = [ m0 ]

            others.each_with_index do |m, i|
              minutes << m if (bits >> i) & 1 == 1
            end

            block.call(minutes.sort)
          end
        end

        def popcount(i)
          i.to_s(2).count('1')
        end
      end

      # Reparses each merged cron with the native cron parser and expands
      # one day in the relevant timezone. Reports any missing, duplicated
      # or extra time point.
      #
      class Verifier

        def initialize(result, opts={})
          @result = result
          @opts = opts || {}
        end

        def verify!

          bad = reports.reject { |r|
            r[:missing].empty? &&
            r[:duplicate].empty? &&
            r[:extra].empty? }

          fail VerifyError.new(bad) if bad.any?

          reports
        end

        def reports

          @result.groups.collect { |group| verify_group(group) }
        end

        protected

        def verify_group(group)

          date = group_date(group)
          zone = group[:date_cron].timezone

          expected = group[:points].keys.sort

          actual = Hash.new(0)
          per_entry = {}

          @result.each do |cron|

            next unless cron.instance_variable_get(:@merge_group_key) == group[:key]

            native = ::Fugit::Cron.parse(cron.to_cron_s)
            times = expand_day(native, date, zone)

            per_entry[cron.to_cron_s] = times
            times.each { |pt| actual[pt] += 1 }
          end

          duplicate = actual.select { |_, c| c > 1 }.keys.sort

          {
            key: group[:key],
            date: date,
            expected: expected,
            actual: actual,
            per_entry: per_entry,
            missing: expected.reject { |pt| actual[pt] > 0 },
            duplicate: duplicate,
            extra: actual.keys.reject { |pt| expected.include?(pt) }.sort }
        end

        # When the caller supplied an explicit date list, verify each
        # date of the group. Otherwise find one matching date.
        #
        def group_date(group)

          dates = @opts[:dates]
          return find_date(group) unless dates

          dates = Array(dates)
          cron = group[:date_cron]

          date = dates.find { |d| date_matches?(group, coerce_date(d)) }

          return coerce_date(date) if date

          fail ArgumentError.new(
            "no supplied date matches #{cron.to_cron_s.inspect}")
        end

        def coerce_date(d)

          case d
          when ::Date then d
          when ::Time, ::EtOrbi::EoTime then ::Date.new(d.year, d.month, d.day)
          when ::String then ::Date.parse(d)
          else d
          end
        end

        def date_matches?(group, date)

          cron = group[:date_cron]
          return false unless (1..12).cover?(date.month)
          return false unless (1..31).cover?(date.day)

          t = make_time(date, 12, cron.timezone)
          tc = ::Fugit::Cron::TimeCursor.new(cron, t)

          cron.month_match?(tc) && cron.day_match?(tc)
        end

        def find_date(group)

          cron = group[:date_cron]
          year = @opts[:year] || 2026
          date = ::Date.new(year, 1, 1)

          (366 * 5).times do

            return date if date_matches?(group, date)

            date += 1
          end

          fail ArgumentError.new(
            "cannot find a date matching #{cron.to_cron_s.inspect}")
        end

        def expand_day(cron, date, zone)

          (0..23).collect_concat { |h|
            (0..59)
              .select { |m| cron.match?(make_time(date, h, zone, m)) }
              .collect { |m| [ h, m ] } }
        end

        def make_time(date, hour, zone, minute=0)

          s = format('%s %02d:%02d:00', date.strftime('%F'), hour, minute)
          s = "#{s} #{zone.name}" if zone

          ::EtOrbi.make_time(s)
        end
      end
    end

    class << self

      def merge(*sources, **opts)

        if sources.empty? && opts.keys.any? { |k|
          !Merge::MERGE_OPTION_KEYS.include?(k.to_s)
        }
          sources, opts = [ opts ], {}
        end

        sources = unwrap(sources)
        Merge.merge(sources, opts)
      end
      alias merge_nat merge
      alias merge_crons merge

      def do_merge(*sources, **opts)

        if sources.empty? && opts.keys.any? { |k|
          !Merge::MERGE_OPTION_KEYS.include?(k.to_s)
        }
          sources, opts = [ opts ], {}
        end

        sources = unwrap(sources)
        Merge.do_merge(sources, opts)
      end
      alias do_merge_nat do_merge
      alias do_merge_crons do_merge

      alias parse_merge merge

      def merge_schedules(*sources, **opts)
        merge(*sources, **opts)
      end

      protected

      def unwrap(sources)

        sources.length == 1 ? sources.first : sources
      end
    end

    MergeResult = Merge::Result
    Merger = Merge
    NaturalMerge = Merge
  end
end
