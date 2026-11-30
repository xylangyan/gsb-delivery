require "digest"
require "json"
require "base64"
require "time"

module IceCube
  # Audited, source-aware pagination for occurrences.
  #
  # This is intentionally separate from Schedule#occurrences_between, whose
  # default behaviour is unchanged. A page is made of rows keyed by the actual
  # instant of an occurrence, not by its local wall-clock rendering. All
  # recurrence sources (recurrence rules and one-off recurrence times) that
  # land on the same instant are merged into one row.
  module Audit
    DEFAULT_PAGE_SIZE = 10
    CURSOR_VERSION = 1

    class Error < ArgumentError; end

    # Raised when a continuation token was issued for a different ruleset or
    # window configuration. The caller must restart from the first page.
    class StaleCursorError < Error
      def stale?
        true
      end

      def expired?
        true
      end
    end

    class InvalidCursorError < Error; end

    # A canonical, immutable view of the rules that produced a page. The
    # revision is a digest of the IDs, rule configuration, times, and window
    # duration. It is what makes an old continuation token detectable.
    class Snapshot
      attr_reader :schedule, :start_time, :duration, :recurrence_sources,
        :exception_sources, :revision

      def initialize(schedule)
        @schedule = schedule
        @start_time = schedule.start_time
        @duration = schedule.duration
        @recurrence_sources = build_recurrence_sources
        @exception_sources = build_exception_sources
        @revision = Digest::SHA256.hexdigest(JSON.generate(Audit.canonical(revision_data)))
      end

      def all_sources
        @recurrence_sources + @exception_sources
      end

      def reset!
        all_sources.each do |source|
          source.rule.reset if source.rule.respond_to?(:reset)
        end
      end

      def full_required?
        @recurrence_sources.any? { |source| source.rule.respond_to?(:full_required?) && source.rule.full_required? } ||
          @exception_sources.any? { |source| source.rule.respond_to?(:full_required?) && source.rule.full_required? }
      end

      # Capture the iteration state of every stateful rule. Continuation cannot
      # simply restart a rule at "last row + 1": rules with realignment (for
      # example hourly rules with hour_of_day) would pick a different anchor
      # and change both order and provenance.
      def capture_state
        all_sources.each_with_object({}) do |source, state|
          rule = source.rule
          next unless rule
          state[source.state_key] = {
            time: rule.instance_variable_get(:@time),
            start_time: rule.instance_variable_get(:@start_time),
            uses: rule.instance_variable_get(:@uses)
          }
        end
      end

      # State is serialized as instants only; it is decoded back into the
      # schedule's own zone so DST-sensitive rules keep the same anchor.
      def capture_serializable_state
        capture_state.each_with_object({}) do |(key, state), result|
          result[key] = {
            "time" => state[:time] && state[:time].to_r.to_s,
            "start_time" => state[:start_time] && state[:start_time].to_r.to_s,
            "uses" => state[:uses]
          }
        end
      end

      def restore_state(state)
        return if state.nil?
        raise InvalidCursorError, "invalid continuation cursor state" unless state.is_a?(Hash)

        all_sources.each do |source|
          rule = source.rule
          saved = state[source.state_key] || state[source.state_key.to_sym]
          next unless rule && saved.is_a?(Hash)

          rule.instance_variable_set(:@time, decode_state_time(saved[:time] || saved["time"]))
          rule.instance_variable_set(
            :@start_time,
            decode_state_time(saved[:start_time] || saved["start_time"])
          )
          if rule.instance_variable_defined?(:@uses)
            rule.instance_variable_set(:@uses, saved[:uses] || saved["uses"])
          end
        end
      rescue ArgumentError, TypeError
        raise InvalidCursorError, "invalid continuation cursor state"
      end

      # Probe every source and return the earliest instant together with every
      # source that emitted it. Counts are only charged to sources that
      # actually emitted the winning instant.
      def next_candidate(time, closing_time)
        min_time = nil
        matched = []

        @recurrence_sources.each do |source|
          candidate = source.rule.next_time(
            time,
            @start_time,
            min_time || closing_time,
            increment: false
          )
          next unless candidate

          if min_time.nil? || candidate < min_time
            min_time = candidate
            matched = [source]
          elsif candidate == min_time
            matched << source
          end
        rescue StopIteration
          next
        end

        return unless min_time

        matched.each do |source|
          source.rule.increment_uses if source.rule.respond_to?(:increment_uses)
        end
        [min_time, matched]
      end

      # Every exception source that cancels the supplied instant. Exceptions
      # that do not hit a recurrence candidate are never consulted for a row,
      # which is why orphan exclusions do not appear in the audit.
      def exception_sources_at(time)
        @exception_sources.select do |source|
          source.rule.on?(time, @start_time)
        rescue StopIteration
          false
        end
      end

      def to_h
        {
          start_time: @start_time,
          duration: @duration,
          revision: @revision,
          recurrence_sources: @recurrence_sources.map(&:to_h),
          exception_sources: @exception_sources.map(&:to_h)
        }
      end

      private

      def build_recurrence_sources
        all_rules = @schedule.instance_variable_get(:@all_recurrence_rules) || []
        recurrence_rules = @schedule.recurrence_rules

        if recurrence_rules.empty?
          [Source.new(:implicit_start, 0, SingleOccurrenceRule.new(@start_time), @start_time, @start_time)] +
            all_rules.each_with_index.map do |rule, index|
              if rule.is_a?(SingleOccurrenceRule)
                Source.new(:recurrence_time, index, rule, rule.time, @start_time)
              else
                Source.new(:recurrence_rule, index, rule, nil, @start_time)
              end
            end
        else
          rule_index = 0
          time_index = 0
          all_rules.map do |rule|
            if rule.is_a?(SingleOccurrenceRule)
              source = Source.new(:recurrence_time, time_index, rule, rule.time, @start_time)
              time_index += 1
              source
            else
              source = Source.new(:recurrence_rule, rule_index, rule, nil, @start_time)
              rule_index += 1
              source
            end
          end
        end
      end

      def build_exception_sources
        all_rules = @schedule.instance_variable_get(:@all_exception_rules) || []
        rule_index = 0
        time_index = 0

        all_rules.map do |rule|
          if rule.is_a?(SingleOccurrenceRule)
            source = Source.new(:exception_time, time_index, rule, rule.time, @start_time)
            time_index += 1
            source
          else
            source = Source.new(:exception_rule, rule_index, rule, nil, @start_time)
            rule_index += 1
            source
          end
        end
      end

      def revision_data
        {
          start_time: @start_time,
          duration: @duration,
          recurrence_sources: @recurrence_sources.map(&:revision_data),
          exception_sources: @exception_sources.map(&:revision_data)
        }
      end

      private

      def decode_state_time(value)
        return if value.nil?
        time = Time.at(Rational(value.to_s))
        TimeUtil.match_zone(time, @start_time)
      end
    end

    # One recurrence or exception source in a snapshot.
    class Source
      attr_reader :kind, :index, :rule, :time, :id

      def initialize(kind, index, rule, time, start_time)
        @kind = kind
        @index = index
        @rule = rule
        @time = time
        @start_time = start_time
        @id = source_id
      end

      def recurrence?
        @kind == :recurrence_rule || @kind == :recurrence_time || @kind == :implicit_start
      end

      def exception?
        @kind == :exception_rule || @kind == :exception_time
      end

      def rule?
        @kind == :recurrence_rule || @kind == :exception_rule
      end

      def time?
        @kind == :recurrence_time || @kind == :exception_time
      end

      def implicit_start?
        @kind == :implicit_start
      end

      def type
        @kind
      end

      def object
        @rule || @time
      end

      def configuration
        if @rule
          @rule.respond_to?(:time) && @rule.is_a?(SingleOccurrenceRule) ? @rule.time : @rule.to_hash
        else
          @time
        end
      end

      def revision_data
        {id: @id, kind: @kind, index: @index, configuration: configuration}
      end

      def state_key
        "#{@kind}:#{@index}"
      end

      def to_h
        {
          id: @id,
          kind: @kind,
          type: @kind,
          index: @index,
          rule: @rule,
          time: @time,
          configuration: configuration
        }
      end

      private

      def source_id
        return "start" if @kind == :implicit_start
        return @index if @rule.nil? || @rule.id.nil?

        @rule.id
      end
    end

    # A single actual instant in the audited window.
    class Row
      include Comparable

      attr_reader :time, :occurrence, :sources, :exception_sources

      def initialize(snapshot, time, sources, exception_sources)
        @snapshot = snapshot
        @time = time
        @sources = sources
        @exception_sources = exception_sources
        @occurrence = Occurrence.new(time, time + snapshot.duration)
      end

      def start_time
        @time
      end
      alias_method :occurrence_time, :start_time
      alias_method :scheduled_at, :start_time
      alias_method :at, :start_time
      alias_method :scheduled_time, :start_time

      def end_time
        @occurrence.end_time
      end
      alias_method :finish_time, :end_time

      def duration
        @occurrence.duration
      end

      def rule_sources
        @sources.select { |source| source.kind == :recurrence_rule }
      end

      def recurrence_time_sources
        @sources.select { |source| source.kind == :recurrence_time }
      end
      alias_method :overtime_sources, :recurrence_time_sources

      def rule_ids
        rule_sources.map(&:id)
      end
      alias_method :arrangement_ids, :rule_ids
      alias_method :recurrence_rule_ids, :rule_ids
      alias_method :schedule_ids, :rule_ids

      def recurrence_time_ids
        recurrence_time_sources.map(&:id)
      end
      alias_method :overtime_ids, :recurrence_time_ids
      alias_method :temporary_ids, :recurrence_time_ids
      alias_method :adhoc_ids, :recurrence_time_ids
      alias_method :additional_ids, :recurrence_time_ids

      def recurrence_ids
        @sources.map(&:id)
      end
      alias_method :departure_ids, :recurrence_ids
      alias_method :occurrence_ids, :recurrence_ids

      def exception_rule_ids
        exception_rule_sources.map(&:id)
      end
      alias_method :exclusion_rule_ids, :exception_rule_ids

      def exception_time_ids
        exception_time_sources.map(&:id)
      end
      alias_method :exclusion_time_ids, :exception_time_ids

      def exception_ids
        @exception_sources.map(&:id)
      end
      alias_method :exclusion_ids, :exception_ids
      alias_method :excluded_by_ids, :exception_ids
      alias_method :canceled_by_ids, :exception_ids
      alias_method :cancelled_by_ids, :exception_ids

      def exception_rule_sources
        @exception_sources.select { |source| source.kind == :exception_rule }
      end
      alias_method :exclusion_rule_sources, :exception_rule_sources

      def exception_time_sources
        @exception_sources.select { |source| source.kind == :exception_time }
      end
      alias_method :exclusion_time_sources, :exception_time_sources

      def all_sources
        @sources + @exception_sources
      end
      alias_method :provenance, :all_sources

      def exceptions
        @exception_sources
      end
      alias_method :exclusions, :exceptions

      def departing?
        @exception_sources.empty?
      end
      alias_method :departs?, :departing?
      alias_method :departed?, :departing?
      alias_method :departure?, :departing?
      alias_method :occurs?, :departing?
      alias_method :kept?, :departing?

      def excluded?
        !departing?
      end
      alias_method :cancelled?, :excluded?
      alias_method :canceled?, :excluded?
      alias_method :skipped?, :excluded?

      def key
        @time.to_r
      end

      def <=>(other)
        @time <=> other.time
      end

      def ==(other)
        other.is_a?(Row) && key == other.key &&
          recurrence_ids == other.recurrence_ids &&
          exception_ids == other.exception_ids
      end

      def [](key)
        case key.to_sym
        when :time, :at, :occurrence_time, :start_time, :scheduled_at, :scheduled_time
          @time
        when :occurrence
          @occurrence
        when :rule_ids, :arrangement_ids, :recurrence_rule_ids, :schedule_ids
          rule_ids
        when :recurrence_time_ids, :overtime_ids, :temporary_ids, :adhoc_ids, :additional_ids
          recurrence_time_ids
        when :recurrence_ids, :departure_ids, :occurrence_ids
          recurrence_ids
        when :exception_ids, :exclusion_ids, :excluded_by_ids, :canceled_by_ids, :cancelled_by_ids
          exception_ids
        when :exception_rule_ids, :exclusion_rule_ids
          exception_rule_ids
        when :exception_time_ids, :exclusion_time_ids
          exception_time_ids
        when :departing, :departs, :departed
          departing?
        when :excluded, :cancelled, :canceled
          excluded?
        when :sources, :provenance, :all_sources
          all_sources
        when :exceptions, :exclusions, :exception_sources
          @exception_sources
        else
          raise KeyError, "unknown audit row key: #{key.inspect}"
        end
      end

      def to_h
        {
          time: @time,
          occurrence: @occurrence,
          rule_ids: rule_ids,
          recurrence_time_ids: recurrence_time_ids,
          recurrence_ids: recurrence_ids,
          exception_rule_ids: exception_rule_ids,
          exception_time_ids: exception_time_ids,
          exception_ids: exception_ids,
          departing: departing?,
          excluded: excluded?,
          sources: @sources,
          exceptions: @exception_sources
        }
      end

      def inspect
        "#<#{self.class.name} time=#{@time.inspect} rule_ids=#{rule_ids.inspect} " \
          "recurrence_time_ids=#{recurrence_time_ids.inspect} " \
          "exception_ids=#{exception_ids.inspect} departing=#{departing?}>"
      end
    end

    # Opaque continuation token. It records the revision, the actual instant
    # of the last delivered row (not the last departing row), the window, and
    # the page size.
    class Cursor
      attr_reader :revision, :after, :window_start, :window_end, :page_size,
        :issued_at, :version, :state

      def initialize(revision:, after:, window_start:, window_end:, page_size:,
        issued_at: nil, version: CURSOR_VERSION, state: nil)
        @revision = revision
        @after = after
        @window_start = window_start
        @window_end = window_end
        @page_size = page_size
        @issued_at = issued_at || Time.now
        @version = version
        @state = state || {}
      end

      def after_time
        @after
      end
      alias_method :last_time, :after_time

      def to_h
        {
          version: @version,
          revision: @revision,
          after: @after.to_r.to_s,
          window_start: @window_start.to_r.to_s,
          window_end: @window_end.to_r.to_s,
          page_size: @page_size,
          issued_at: @issued_at.utc.iso8601(9),
          state: @state
        }
      end
      alias_method :as_json, :to_h

      def to_json(*args)
        JSON.generate(to_h, *args)
      end

      def to_s
        Base64.urlsafe_encode64(JSON.generate(to_h), padding: false)
      end
      alias_method :token, :to_s
      alias_method :continuation_token, :to_s
      alias_method :page_token, :to_s

      def inspect
        "#<#{self.class.name} revision=#{@revision[0, 12]} after=#{@after.inspect} " \
          "window=#{@window_start.inspect}..#{@window_end.inspect} page_size=#{@page_size}>"
      end

      class << self
        def coerce(value)
          case value
          when Cursor
            value
          when String
            parse(value)
          when Hash
            from_h(value)
          else
            raise InvalidCursorError, "invalid continuation cursor: #{value.inspect}"
          end
        end

        def parse(token)
          from_h(JSON.parse(Base64.urlsafe_decode64(token)))
        rescue JSON::ParserError, ArgumentError => error
          raise InvalidCursorError, "invalid continuation cursor: #{error.message}"
        end

        def from_h(hash)
          data = hash.each_with_object({}) { |(key, value), result| result[key.to_sym] = value }
          version = data[:version] || CURSOR_VERSION
          unless version.to_i == CURSOR_VERSION
            raise InvalidCursorError, "unsupported continuation cursor version: #{version.inspect}"
          end

          new(
            revision: data.fetch(:revision),
            after: time_from_rational(data.fetch(:after)),
            window_start: time_from_rational(data.fetch(:window_start)),
            window_end: time_from_rational(data.fetch(:window_end)),
            page_size: data.fetch(:page_size).to_i,
            issued_at: data[:issued_at] && Time.iso8601(data[:issued_at].to_s),
            version: version,
            state: data[:state] || {}
          )
        rescue KeyError => error
          raise InvalidCursorError, "invalid continuation cursor: missing #{error.key}"
        end

        private

        def time_from_rational(value)
          Time.at(Rational(value.to_s))
        end
      end
    end

    # Iterates rows in actual-instant order, merging all sources at each
    # instant. It stops as soon as the consumer stops pulling rows.
    class Scanner
      def initialize(snapshot, window_start, window_end, after: nil, state: nil)
        @snapshot = snapshot
        @window_start = window_start
        @window_end = window_end
        @after = after
        @state = state
      end

      def each_row
        return enum_for(:each_row) unless block_given?

        @snapshot.reset!
        start = @snapshot.full_required? ? @snapshot.start_time : @window_start
        start = @snapshot.start_time if start < @snapshot.start_time

        if @state && !@state.empty?
          @snapshot.restore_state(@state)
        end

        if @after && (!@snapshot.full_required? || (@state && !@state.empty?))
          resumed = @after + 1
          start = resumed if resumed > start
        end

        time = start
        loop do
          candidate, sources = @snapshot.next_candidate(time, @window_end)
          break unless candidate
          break if candidate > @window_end

          if candidate >= @window_start && (!@after || candidate > @after)
            exceptions = @snapshot.exception_sources_at(candidate)
            yield Row.new(@snapshot, candidate, sources, exceptions)
          end
          time = candidate + 1
        end
      end
    end

    # One page of audited rows plus its continuation token.
    class Page
      include Enumerable

      attr_reader :rows, :next_cursor, :window, :snapshot, :page_size, :schedule

      def initialize(schedule:, rows:, next_cursor:, window:, snapshot:, page_size:)
        @schedule = schedule
        @rows = rows
        @next_cursor = next_cursor
        @window = window
        @snapshot = snapshot
        @page_size = page_size
      end

      def each(&block)
        @rows.each(&block)
      end

      def [](index)
        @rows[index]
      end

      def size
        @rows.size
      end
      alias_method :length, :size
      alias_method :count, :size

      def empty?
        @rows.empty?
      end

      def first(*args)
        @rows.first(*args)
      end

      def last(*args)
        @rows.last(*args)
      end

      def entries
        @rows
      end
      alias_method :items, :entries
      alias_method :records, :entries
      alias_method :results, :entries
      alias_method :occurrences, :entries

      def has_next?
        !@next_cursor.nil?
      end
      alias_method :has_more?, :has_next?
      alias_method :more?, :has_next?
      alias_method :next?, :has_next?

      def cursor
        @next_cursor
      end
      alias_method :continuation, :cursor
      alias_method :continuation_token, :cursor
      alias_method :page_token, :cursor

      def next_page
        return nil unless has_next?

        @schedule.audit_occurrences_between(
          @window.begin,
          @window.end,
          cursor: @next_cursor,
          per_page: @page_size
        )
      end
      alias_method :succ, :next_page

      def revision
        @snapshot.revision
      end

      def to_h
        {
          rows: @rows.map(&:to_h),
          next_cursor: @next_cursor,
          has_next: has_next?,
          window: @window,
          revision: revision,
          page_size: @page_size
        }
      end

      def inspect
        "#<#{self.class.name} size=#{size} window=#{@window.inspect} " \
          "has_next=#{has_next?} revision=#{revision[0, 12]}>"
      end
    end

    class << self
      # Stable, order-independent canonical representation used for the
      # revision digest.
      def canonical(value)
        case value
        when Hash
          value.map { |key, item| [canonical(key), canonical(item)] }.sort_by { |key, _| key.to_s }
        when Array
          value.map { |item| canonical(item) }
        when Time
          ["time", value.to_r.numerator, value.to_r.denominator, value.utc_offset]
        when DateTime
          ["datetime", value.to_time.to_r.numerator, value.to_time.to_r.denominator]
        when Date
          ["date", value.iso8601]
        when Rational
          ["rational", value.numerator, value.denominator]
        when Symbol
          ["symbol", value.to_s]
        when Numeric, String, true, false, nil
          value
        else
          value.to_s
        end
      end
    end
  end

  # Convenient top-level names, matching the public IceCube namespace.
  AuditPage = Audit::Page
  AuditRow = Audit::Row
  AuditCursor = Audit::Cursor
  AuditSnapshot = Audit::Snapshot
  OccurrencePage = Audit::Page
  OccurrenceAudit = Audit::Row
  StaleCursorError = Audit::StaleCursorError
  CursorExpiredError = Audit::StaleCursorError
  InvalidCursorError = Audit::InvalidCursorError
end
