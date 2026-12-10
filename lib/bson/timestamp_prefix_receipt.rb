# frozen_string_literal: true

module BSON
  # A compact, serializable description of a TimestampPrefixPlan.
  #
  # A receipt stores the plan's segments rather than every ticket. It can be
  # written as JSON, read back, and queried for the ticket at any position,
  # for the ticket covering a Timestamp, and for the plan's totals without
  # materializing the tickets.
  class TimestampPrefixReceipt
    # @return [ Array<TimestampPrefixPlan::Segment> ] The segments.
    attr_reader :segments

    # @return [ Integer ] The total number of tickets.
    attr_reader :ticket_count

    # @param [ TimestampPrefixPlan, Array<TimestampPrefixPlan::Segment> ] plan
    #   The plan or its segments.
    def initialize(plan)
      @segments = plan.is_a?(TimestampPrefixPlan) ? plan.segments : plan
      @segments = @segments.sort.freeze
      number = 1
      @segments.each do |segment|
        segment.ticket_start = number
        number += segment.count
      end
      @ticket_count = number - 1
      freeze
    end

    # The receipt as plain arrays and hashes.
    #
    # @return [ Array<Hash> ] The serialized segments.
    def to_a
      segments.map(&:to_h)
    end
    alias_method :to_h, :to_a

    # The JSON representation.
    #
    # @return [ String ] The JSON text.
    def to_json(*args)
      require 'json'
      { 'ticket_count' => ticket_count, 'segments' => to_a }.to_json(*args)
    end

    # Reads a receipt from JSON text.
    #
    # @param [ String ] text The JSON text.
    # @return [ TimestampPrefixReceipt ] The receipt.
    def self.from_json(text)
      require 'json'
      parsed = ::JSON.parse(text)
      from_a(parsed['segments'] || parsed[:segments])
    end

    # Reads a receipt from serialized segments.
    #
    # @param [ Array<Hash> ] value The segments.
    # @return [ TimestampPrefixReceipt ] The receipt.
    def self.from_a(value)
      new(value.map { |hash| TimestampPrefixPlan::Segment.from_h(hash) })
    end

    class << self
      alias_method :from_h, :from_a
      alias_method :load, :from_a
    end

    # The plan described by the receipt.
    #
    # @return [ TimestampPrefixPlan ] The plan.
    def plan
      TimestampPrefixPlan.new(segments)
    end

    # The ticket with the given number.
    #
    # @param [ Integer ] number The one-based ticket number.
    # @return [ TimestampPrefixPlan::Ticket, nil ] The ticket.
    def ticket(number)
      plan.ticket(number)
    end
    alias_method :at, :ticket
    alias_method :ticket_at, :ticket

    # The prefix of the ticket with the given number.
    #
    # @param [ Integer ] number The one-based ticket number.
    # @return [ TimestampPrefix, nil ] The prefix.
    def prefix_at(number)
      plan.prefix_at(number)
    end

    # The native Timestamp of a complete prefix ticket.
    #
    # @param [ Integer ] number The one-based ticket number.
    # @return [ Timestamp, nil ] The timestamp.
    def timestamp_at(number)
      plan.timestamp(number)
    end

    # The ticket covering the Timestamp.
    #
    # @param [ Timestamp ] timestamp The timestamp.
    # @return [ TimestampPrefixPlan::Ticket, nil ] The covering ticket.
    def ticket_for(timestamp)
      plan.ticket_for(timestamp)
    end
    alias_method :cover_for, :ticket_for

    # The ticket whose prefix is exactly the prefix.
    #
    # @param [ TimestampPrefix, String, Array<Integer> ] prefix The prefix.
    # @return [ TimestampPrefixPlan::Ticket, nil ] The ticket.
    def ticket_for_prefix(prefix)
      plan.ticket_for_prefix(prefix)
    end
    alias_method :rank, :ticket_for_prefix

    # @return [ Integer ] The number of tickets.
    def size
      ticket_count
    end
    alias_method :total, :size
    alias_method :cardinality, :size

    # @return [ String ] A readable representation.
    def inspect
      "#<BSON::TimestampPrefixReceipt #{ticket_count} tickets in " \
        "#{segments.length} segments>"
    end
  end
end
