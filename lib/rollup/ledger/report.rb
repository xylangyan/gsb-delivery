class Rollup
  module Ledger
    module States
      EMPTY = :empty
      EXPLICIT_NULL = :explicit_null
      ZERO = :zero
      PENDING = :pending
      CONFIRMED = :confirmed
      CONFLICT = :conflict

      ALL = [EMPTY, EXPLICIT_NULL, ZERO, PENDING, CONFIRMED, CONFLICT].freeze
      DEFINITIVE = [EMPTY, EXPLICIT_NULL, ZERO, CONFIRMED].freeze

      def self.normalize(state)
        s = state.to_sym
        s = EXPLICIT_NULL if s == :null
        raise ArgumentError, "Unknown ledger state: #{state.inspect}" unless ALL.include?(s)
        s
      end
    end

    class Conflict
      attr_reader :date, :kind, :message, :details

      def initialize(date:, kind:, message:, details: {})
        @date = Support.coerce_date(date)
        @kind = kind.to_sym
        @message = message
        @details = details || {}
      end

      def to_h
        {date: @date.iso8601, kind: @kind, message: @message, details: @details}
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end
    end

    class Publication
      attr_reader :zone, :date, :version, :state, :value, :count,
                  :range_min, :range_max, :fingerprint, :sources, :ticket_ids,
                  :revoked_ticket_ids, :covered_windows, :uncovered_windows,
                  :conflicts, :created_at, :note

      def initialize(zone:, date:, version:, state:, fingerprint:,
                     value: nil, count: nil, range_min: nil, range_max: nil,
                     sources: [], ticket_ids: [], revoked_ticket_ids: [],
                     covered_windows: [], uncovered_windows: [], conflicts: [],
                     created_at: nil, note: nil)
        @zone = zone.to_s
        @date = Support.coerce_date(date)
        @version = version.to_i
        @state = States.normalize(state)
        @value = Support.normalize_amount(value)
        @count = count
        @range_min = range_min
        @range_max = range_max
        @fingerprint = fingerprint
        @sources = sources
        @ticket_ids = ticket_ids
        @revoked_ticket_ids = revoked_ticket_ids
        @covered_windows = covered_windows
        @uncovered_windows = uncovered_windows
        @conflicts = conflicts
        @created_at = Support.coerce_time(created_at) if created_at
        @created_at ||= Time.now.utc
        @note = note
      end

      def self.from_report(report, version:, created_at: nil, note: nil)
        new(
          zone: report.zone, date: report.date, version: version,
          state: report.state, value: report.value, count: report.count,
          range_min: report.range_min, range_max: report.range_max,
          fingerprint: report.fingerprint, sources: report.sources,
          ticket_ids: report.ticket_ids, revoked_ticket_ids: report.revoked_ticket_ids,
          covered_windows: report.covered_windows.map(&:to_h),
          uncovered_windows: report.uncovered_windows.map(&:to_h),
          conflicts: report.conflicts.map(&:to_h),
          created_at: created_at, note: note
        )
      end

      def to_h
        {
          zone: @zone, date: @date.iso8601, version: @version, state: @state,
          value: @value, count: @count, range_min: @range_min, range_max: @range_max,
          fingerprint: @fingerprint, sources: @sources, ticket_ids: @ticket_ids,
          revoked_ticket_ids: @revoked_ticket_ids,
          covered_windows: @covered_windows, uncovered_windows: @uncovered_windows,
          conflicts: @conflicts, created_at: @created_at.utc.iso8601, note: @note
        }
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end

      def self.from_h(h)
        h = h.transform_keys(&:to_sym)
        new(
          zone: h[:zone], date: h[:date], version: h[:version], state: h[:state],
          value: h[:value], count: h[:count], range_min: h[:range_min], range_max: h[:range_max],
          fingerprint: h[:fingerprint], sources: h[:sources] || [], ticket_ids: h[:ticket_ids] || [],
          revoked_ticket_ids: h[:revoked_ticket_ids] || [],
          covered_windows: h[:covered_windows] || [], uncovered_windows: h[:uncovered_windows] || [],
          conflicts: h[:conflicts] || [], created_at: h[:created_at], note: h[:note]
        )
      end
    end

    class DayReport
      attr_reader :zone, :date, :state, :value, :count, :range_min, :range_max,
                  :covered_windows, :uncovered_windows, :sources, :source_ids,
                  :ticket_ids, :revoked_ticket_ids, :conflicts, :fingerprint,
                  :generated_at, :latest_publication, :evidence_count, :receipt_count

      def initialize(attrs)
        attrs = attrs.transform_keys(&:to_sym)
        @zone = attrs[:zone].to_s
        @date = Support.coerce_date(attrs[:date])
        @state = States.normalize(attrs[:state])
        @value = Support.normalize_amount(attrs[:value])
        @count = attrs[:count]
        @range_min = attrs[:range_min]
        @range_max = attrs[:range_max]
        @covered_windows = attrs[:covered_windows] || []
        @uncovered_windows = attrs[:uncovered_windows] || []
        @sources = attrs[:sources] || []
        @source_ids = attrs[:source_ids] || @sources.map { |s| s.is_a?(Hash) ? s["id"] || s[:id] : s }
        @ticket_ids = attrs[:ticket_ids] || []
        @revoked_ticket_ids = attrs[:revoked_ticket_ids] || []
        @conflicts = attrs[:conflicts] || []
        @fingerprint = attrs[:fingerprint]
        @generated_at = attrs[:generated_at] || Time.now.utc
        @latest_publication = attrs[:latest_publication]
        @evidence_count = attrs[:evidence_count] || 0
        @receipt_count = attrs[:receipt_count] || @sources.size
      end

      def empty?
        @state == States::EMPTY
      end

      def explicit_null?
        @state == States::EXPLICIT_NULL
      end
      alias null? explicit_null?

      def zero?
        @state == States::ZERO
      end

      def pending?
        @state == States::PENDING
      end
      alias unverified? pending?

      def confirmed?
        @state == States::CONFIRMED
      end

      def conflict?
        @state == States::CONFLICT || @conflicts.any?
      end

      def definitive?
        States::DEFINITE.include?(@state)
      end

      def feasible_range
        [@range_min, @range_max]
      end

      def bounded?
        !@range_min.nil? && !@range_max.nil? &&
          @range_max != INFINITY && @range_min != -INFINITY
      end

      def coverage_complete?
        @uncovered_windows.empty?
      end

      def verified_periods
        @covered_windows.map { |w| w.respond_to?(:to_h) ? w.to_h : w }
      end

      def unverified_periods
        @uncovered_windows.map { |w| w.respond_to?(:to_h) ? w.to_h : w }
      end

      def latest_published_value
        @latest_publication&.value
      end

      def latest_published_state
        @latest_publication&.state
      end

      def to_h
        {
          zone: @zone, date: @date.iso8601, state: @state, value: @value, count: @count,
          feasible_range: feasible_range, range_min: @range_min, range_max: @range_max,
          bounded: bounded?, coverage_complete: coverage_complete?,
          verified_periods: verified_periods, unverified_periods: unverified_periods,
          sources: @sources, source_ids: @source_ids, ticket_ids: @ticket_ids,
          revoked_ticket_ids: @revoked_ticket_ids,
          conflicts: @conflicts.map { |c| c.respond_to?(:to_h) ? c.to_h : c },
          fingerprint: @fingerprint, generated_at: @generated_at.utc.iso8601,
          latest_publication: @latest_publication&.to_h
        }
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end

      def to_json(*args)
        Support.canonical_json(to_h)
      end

      def inspect
        "#<Rollup::Ledger::DayReport #{@zone}/#{@date} state=#{@state} value=#{@value.inspect} " \
          "range=#{@range_min.inspect}..#{@range_max.inspect} sources=#{@source_ids.size} " \
          "conflicts=#{@conflicts.size}>"
      end
    end
  end
end
