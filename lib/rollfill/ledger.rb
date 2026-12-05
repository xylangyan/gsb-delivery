# frozen_string_literal: true

require 'json'

module Rollfill
  # Append-only event ledger for one column of one quality desk volume.
  #
  # Events are never rewritten: withdrawal appends +withdraw+, re-adjudication
  # appends +reapprove+ with a fresh sequence. Original measurements are kept
  # separately from fill tickets as +observation+ events and can be appended at
  # any time, including later than the orders they eventually invalidate.
  class Ledger
    class Error < StandardError; end
    class Conflict < Error; end

    attr_reader :column, :events

    def initialize(column)
      @column = column
      @events = []
    end

    def next_seq
      events.size + 1
    end

    def empty?
      events.empty?
    end

    # Approve a fill order. The order definition is captured at execution time,
    # so an existing id must go through reapprove rather than be approved again.
    def approve(order, seq: next_seq)
      validate_seq!(seq)
      if known_order?(order.id)
        raise Conflict,
          "order #{order.id.inspect} already exists; use reapprove"
      end
      append(:approve, order.to_h, seq)
    end

    # Withdraw an approved (or previously re-approved) order.
    def withdraw(order_id, seq: next_seq)
      validate_seq!(seq)
      raise Conflict, "unknown order #{order_id.inspect}" unless
        known_order?(order_id)
      append(:withdraw, {order_id: order_id}, seq)
    end

    # Re-adjudicate a withdrawn order, optionally with a new definition.
    def reapprove(order, seq: next_seq)
      validate_seq!(seq)
      raise Conflict, "unknown order #{order.id.inspect}" unless
        known_order?(order.id)
      append(:reapprove, order.to_h, seq)
    end

    # Archive one original measurement (a complete-observation template row).
    # value == 0 is a genuine observed zero, distinguishable from a
    # manufactured zero. NaN is not a measurement: archive a missing range.
    def add_observation(row, value, seq: next_seq)
      validate_seq!(seq)
      unless row.is_a?(Integer) && row >= 0
        raise ArgumentError, "row must be a non-negative integer"
      end
      if value.is_a?(Float) && value.nan?
        raise ArgumentError, "NaN is not a measurement; use add_missing_range"
      end
      append(:observation, {row: row, value: value}, seq)
    end

    # Archive a whole missing stretch as one range entry: rows inside the
    # range are recorded as missing, observed rows inside it are untouched.
    def add_missing_range(first_row, last_row, seq: next_seq)
      validate_seq!(seq)
      unless first_row.is_a?(Integer) && first_row >= 0 &&
             last_row.is_a?(Integer) && first_row <= last_row
        raise ArgumentError, "invalid missing range"
      end
      append(:observation, {missing_from: first_row, missing_to: last_row}, seq)
    end

    def known_order?(order_id)
      events.any? { |event| event.order_id == order_id }
    end

    # A new ledger containing only events up to +seq+ (a historical version).
    def prefix(seq)
      Ledger.new(column).tap do |child|
        events.each do |event|
          child.events << event if event.seq <= seq
        end
      end
    end

    # Effective active order definitions at the current ledger head, ordered by
    # the sequence at which each currently-active approval happened.
    def active_orders
      Materializer.new(self).active_orders
    end

    def append(type, payload, seq)
      event = Event.new(seq, type, payload)
      events << event
      event
    end

    def validate_seq!(seq)
      raise Conflict, "seq #{seq} already used" if seq <= events.size
      raise Conflict, "gap before seq #{seq}" unless seq == events.size + 1
    end

    # Persistence -----------------------------------------------------------

    def to_h
      {column: column, events: events.map(&:to_h)}
    end

    def to_json(*args)
      JSON.generate(to_h, *args)
    end

    def save(path)
      File.write(path, "#{to_json}\n")
      path
    end

    def self.load(path)
      from_json(File.read(path))
    end

    def self.from_json(string)
      from_h(JSON.parse(string, create_additions: false))
    end

    def self.from_h(hash)
      hash = Rollfill.symbolize(hash)
      ledger = new(hash[:column])
      hash[:events].each do |event_hash|
        ledger.events << Event.from_h(event_hash)
      end
      ledger
    end
  end
end
