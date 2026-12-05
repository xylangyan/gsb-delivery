# frozen_string_literal: true

module Rollfill
  # Canonical materialization of a ledger by full replay.
  #
  # The replay first resolves the lifecycle of every order (its latest active
  # approval wins; a withdrawn order never scans), then lays down original
  # observations and finally runs the still-valid orders by effective seq.
  # Fill cells are never overwritten, so the result is independent of where
  # observations interleave with orders.
  class Materializer
    Snapshot = Struct.new(:order_states, :observations, :missing_ranges,
      :observation_events)

    attr_reader :cells, :history, :order_states, :observations,
      :missing_ranges, :observation_events

    def self.resolve(ledger)
      order_states = {}
      observations = {}
      missing_ranges = []
      observation_events = []

      ledger.events.each do |event|
        case event.type
        when :approve, :reapprove
          order_states[event.order_id] = {
            defn: FillOrder.from_event(event),
            status: :active,
            seq: event.seq
          }
        when :withdraw
          order_states[event.order_id][:status] = :withdrawn
        when :observation
          if event.payload.key?(:missing_from)
            missing_ranges <<
              (event.payload[:missing_from]..event.payload[:missing_to])
          else
            row = event.payload[:row]
            record = {value: event.payload[:value], seq: event.seq}
            observations[row] = record
            observation_events << [row, record]
          end
        end
      end

      Snapshot.new(order_states, observations, missing_ranges,
        observation_events)
    end

    def initialize(ledger)
      @ledger = ledger
      @cells = {}
      @history = Hash.new { |hash, row| hash[row] = [] }
      snapshot = self.class.resolve(ledger)
      @order_states = snapshot.order_states
      @observations = snapshot.observations
      @missing_ranges = snapshot.missing_ranges
      @observation_events = snapshot.observation_events
      materialize
    end

    def active_orders
      @order_states.values
                    .select { |state| state[:status] == :active }
                    .sort_by { |state| state[:seq] }
    end

    def value(row)
      @cells[row]&.value
    end

    def cell(row)
      @cells[row]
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

    def lineage(row)
      Lineage.report(self, row)
    end

    private

    def universe_max
      candidates = @cells.keys + @observations.keys +
                   @order_states.values.flat_map { |s| s[:defn].rows } +
                   @missing_ranges.flat_map { |range| [range.first, range.last] }
      candidates.max
    end

    def materialize
      apply_observations
      active_orders.each do |state|
        Engine.scan(state[:defn], state[:seq], @cells, @history)
      end
      @history.each_value { |writes| writes.sort_by!(&:seq) }
    end

    def apply_observations
      @observation_events.each do |row, record|
        origin = Origin.observation(row)
        @cells[row] = Cell.new(row, record[:value], origin)
        @history[row] << Write.new(
          record[:seq], nil, record[:value], origin, []
        )
      end
    end
  end
end
