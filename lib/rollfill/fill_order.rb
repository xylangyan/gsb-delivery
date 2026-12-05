# frozen_string_literal: true

module Rollfill
  # An approved fill ticket: one direction over one inclusive original-row
  # range of one column.
  class FillOrder
    FORWARD = :forward
    BACKWARD = :backward
    DIRECTIONS = [FORWARD, BACKWARD].freeze

    attr_reader :id, :direction, :first_row, :last_row

    def initialize(id, direction, first_row, last_row)
      unless DIRECTIONS.include?(direction)
        raise ArgumentError, "unknown direction #{direction.inspect}"
      end
      unless first_row.is_a?(Integer) && last_row.is_a?(Integer) &&
             first_row <= last_row
        raise ArgumentError, "invalid range #{first_row}..#{last_row}"
      end

      @id = id
      @direction = direction
      @first_row = first_row
      @last_row = last_row
      freeze
    end

    def range
      first_row..last_row
    end

    def rows
      range.to_a
    end

    def covers?(row)
      range.cover?(row)
    end

    def overlaps?(other)
      first_row <= other.last_row && other.first_row <= last_row
    end

    def each_row
      if direction == FORWARD
        first_row.upto(last_row) { |row| yield row }
      else
        last_row.downto(first_row) { |row| yield row }
      end
    end

    def to_h
      {
        order_id: id,
        direction: direction.to_s,
        first_row: first_row,
        last_row: last_row
      }
    end

    def self.from_event(event)
      new(
        Rollfill.coerce_id(event.order_id),
        event.payload[:direction].to_sym,
        event.payload[:first_row],
        event.payload[:last_row]
      )
    end
  end
end
