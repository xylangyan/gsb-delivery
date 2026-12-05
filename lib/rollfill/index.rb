# frozen_string_literal: true

module Rollfill
  # Incremental, indexable materialization for a ledger.
  #
  # A full build replays the ledger once (e.g. when a month-old volume is
  # indexed). Afterwards withdrawing one ticket or adding one measurement only
  # recomputes the rows reachable from that change: disjoint tickets of the old
  # volume are never re-flattened or re-executed, while short windows stay
  # queryable with identical results to a full replay.
  class Index
    attr_reader :snapshot

    def self.build(ledger)
      new(ledger).build
    end

    def initialize(ledger)
      @ledger = ledger
      @snapshot = Materializer.resolve(ledger)
      @cells = {}
      @history = Hash.new { |hash, row| hash[row] = [] }
    end

    def build
      apply_observations
      active_orders.each do |state|
        Engine.scan(state[:defn], state[:seq], @cells, @history)
      end
      self
    end

    # Apply one freshly appended ledger event without replaying the volume.
    def append_event(event)
      case event.type
      when :observation
        observation_event(event)
      when :withdraw
        withdraw_event(event)
      when :approve
        approve_event(event, false)
      when :reapprove
        approve_event(event, true)
      end
      event
    end

    # Queries (same surface as Materializer, so Diff/Lineage accept either)

    def cell(row)
      @cells[row]
    end

    def value(row)
      @cells[row]&.value
    end

    def missing?(row)
      !@cells.key?(row)
    end

    def rows
      universe_max.nil? ? (0...0) : 0..universe_max
    end

    def to_a
      rows.map { |row| value(row) }
    end

    def history(row)
      @history[row].dup
    end

    def lineage(row)
      Lineage.new(row, @cells[row], @history[row].dup)
    end

    def active_orders
      @snapshot.order_states.values
                    .select { |state| state[:status] == :active }
                    .sort_by { |state| state[:seq] }
    end

    private

    def observation_event(event)
      payload = event.payload
      if payload.key?(:missing_from)
        @snapshot.missing_ranges <<
          (payload[:missing_from]..payload[:missing_to])
        return
      end

      row = payload[:row]
      record = {value: payload[:value], seq: event.seq}
      @snapshot.observations[row] = record
      @snapshot.observation_events << [row, record]
      origin = Origin.observation(row)
      reapply_region(row..row) do
        @cells[row] = Cell.new(row, payload[:value], origin)
        @history[row] << Write.new(event.seq, nil, payload[:value], origin, [])
      end
    end

    def withdraw_event(event)
      state = @snapshot.order_states.fetch(event.order_id)
      defn = state[:defn]
      state[:status] = :withdrawn
      reapply_region(defn.range, purge_ids: [event.order_id])
    end

    def approve_event(event, reapproval)
      defn = FillOrder.from_event(event)
      old_range = reapproval ?
                    @snapshot.order_states.fetch(event.order_id)[:defn].range :
                    nil
      purge_ids = reapproval ? [event.order_id] : []
      @snapshot.order_states[event.order_id] = {
        defn: defn, status: :active, seq: event.seq
      }
      reapply_region(old_range, defn.range, purge_ids: purge_ids)
    end

    # Recompute only the window reached by the changed ranges. Borrowing can
    # cross the changed range through bridging tickets, so the affected set is
    # the transitive closure over overlapping ranges, not just direct overlaps.
    # +purge_ids+ names tickets whose cells must be cleared regardless of
    # their current lifecycle (a withdrawn ticket or a re-approved old seq).
    def reapply_region(*ranges, purge_ids: [])
      ranges.compact!
      affected = affected_orders(ranges)
      affected_ids = affected.map { |state| state[:defn].id } | purge_ids
      affected_ranges = affected.map { |state| state[:defn].range }
      window = union_window(ranges, affected_ranges)
      reset_window(window, affected_ids)
      yield if block_given?
      affected.sort_by { |state| state[:seq] }.each do |state|
        Engine.scan(state[:defn], state[:seq], @cells, @history)
      end
      reorder_history(window)
    end

    def affected_orders(seed_ranges)
      result = []
      remaining = active_orders
      frontier = seed_ranges
      until frontier.empty?
        hit = remaining.select do |state|
          frontier.any? { |range| overlap?(state[:defn].range, range) }
        end
        break if hit.empty?

        result.concat(hit)
        remaining -= hit
        frontier = hit.map { |state| state[:defn].range }
      end
      result
    end

    # Only cells written by an affected order are removed: cells owned by
    # disjoint tickets of the old volume keep their provenance untouched.
    def reset_window(window, affected_ids)
      return if window.nil?

      window.each do |row|
        cell = @cells[row]
        next unless cell&.writer &&
                    affected_ids.include?(cell.writer.order_id)

        @cells.delete(row)
        @history[row].reject! { |write| affected_ids.include?(write.order_id) }
      end
    end

    def reorder_history(window)
      return if window.nil?

      window.each do |row|
        @history[row].sort_by!(&:seq)
      end
    end

    def union_window(*range_groups)
      all = range_groups.flatten.compact
      return nil if all.empty?

      all.min_by(&:begin).begin..all.max_by(&:end).end
    end

    def overlap?(range, other)
      range.begin <= other.end && other.begin <= range.end
    end

    def apply_observations
      @snapshot.observation_events.each do |row, record|
        origin = Origin.observation(row)
        @cells[row] = Cell.new(row, record[:value], origin)
        @history[row] << Write.new(
          record[:seq], nil, record[:value], origin, []
        )
      end
    end

    def universe_max
      candidates = @cells.keys + @snapshot.observations.keys +
                   @snapshot.order_states.values.flat_map { |s| s[:defn].rows } +
                   @snapshot.missing_ranges.flat_map { |r| [r.begin, r.end] }
      candidates.max
    end
  end
end
