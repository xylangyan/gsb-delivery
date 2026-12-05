# frozen_string_literal: true

module Rollfill
  # Pure fill routine shared by the replay materializer and the incremental
  # index. The scan mirrors Daru::Vector#rolling_fillna! over a bounded range:
  #
  # * carry starts at 0 (Daru's seed);
  # * an already-filled cell updates the carry but is never overwritten;
  # * a missing cell is written from the carry, and a carry that has never met
  #   a supply value is recorded as a manufactured zero owned by this order.
  module Engine
    module_function

    def missing?(value)
      value.nil? || (value.is_a?(Float) && value.nan?)
    end

    # Apply one order against mutable +cells+ (row => Cell) and append every
    # write to +history+ (row => [Write]). Returns the rows actually written.
    def scan(order, seq, cells, history)
      carry = {value: 0, origin: nil, chain: [], synthetic: nil}
      written = []

      order.each_row do |row|
        cell = cells[row]
        if cell
          carry[:value] = cell.value
          carry[:origin] = cell.origin
          carry[:chain] = cell.chain
        else
          write_cell(row, order, seq, carry, cells, history)
          written << row
        end
      end
      written
    end

    def write_cell(row, order, seq, carry, cells, history)
      if carry[:origin].nil?
        carry[:synthetic] ||= Origin.synthetic_zero(row, order.id)
        carry[:origin] = carry[:synthetic]
        carry[:chain] = []
      end
      chain = (carry[:chain] + [order.id]).uniq
      cell = Cell.new(
        row, carry[:value], carry[:origin],
        Writer.new(order.id, seq), chain
      )
      cells[row] = cell
      history[row] << Write.new(seq, order.id, carry[:value],
        carry[:origin], chain)
    end
  end
end
