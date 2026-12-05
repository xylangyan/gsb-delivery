# frozen_string_literal: true

require 'fileutils'

module Rollfill
  # Multi-column coordinator. One ticket id can select a row segment on
  # several columns at once; withdrawing or re-adjudicating that id applies to
  # every column it ever touched, while each column keeps its own append-only
  # ledger and provenance.
  class Board
    attr_reader :desks

    def initialize
      @desks = {}
    end

    def desk(column)
      @desks[column.to_sym] ||= Desk.new(column)
    end

    # +segments+ maps each selected column to an inclusive row Range.
    def approve(ticket_id, direction, segments)
      segments.each do |column, range|
        desk(column).approve(order(ticket_id, direction, range))
      end
      ticket_id
    end

    def reapprove(ticket_id, direction, segments)
      segments.each do |column, range|
        desk(column).reapprove(order(ticket_id, direction, range))
      end
      ticket_id
    end

    # Withdraw the ticket from every column that holds an event for it.
    def withdraw(ticket_id)
      @desks.each_value do |desk|
        desk.withdraw(ticket_id) if desk.ledger.known_order?(ticket_id)
      end
      ticket_id
    end

    def add_observation(column, row, value)
      desk(column).add_observation(row, value)
    end

    def add_missing_range(column, first_row, last_row)
      desk(column).add_missing_range(first_row, last_row)
    end

    def values(column)
      desk(column).values
    end

    def value(column, row)
      desk(column).value(row)
    end

    def cell(column, row)
      desk(column).cell(row)
    end

    def lineage(column, row)
      desk(column).lineage(row)
    end

    def diff(column, row_range, from_seq:, to_seq: nil)
      target = desk(column)
      if to_seq.nil?
        target.diff(row_range, from_seq: from_seq)
      else
        target.diff(row_range, from_seq: from_seq, to_seq: to_seq)
      end
    end

    def save(directory)
      FileUtils.mkdir_p(directory)
      @desks.each do |column, desk|
        desk.ledger.save(File.join(directory, "#{column}.json"))
      end
      @desks.keys
    end

    def self.load(directory)
      board = new
      Dir[File.join(directory, '*.json')].sort.each do |path|
        desk = Desk.load(path)
        board.desks[desk.ledger.column.to_sym] = desk
      end
      board
    end

    private

    def order(ticket_id, direction, range)
      FillOrder.new(ticket_id, direction, range.begin, range.end)
    end
  end
end
