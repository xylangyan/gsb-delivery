# frozen_string_literal: true

module Rollfill
  # Reconstructs the supply visible to one ticket when it effectively ran and
  # compares its scan with a Daru single shot over that exact visible supply.
  class DaruVerifier
    def initialize(ledger, state)
      @ledger = ledger
      @state = state
    end

    def match?
      before = Materializer.new(@ledger.prefix(@state[:seq] - 1)).cells
      order = @state[:defn]
      expected = DaruCheck.rolling_fillna(
        DaruCheck.visible_supply(order, before), order.direction
      )

      cells = before.dup
      history = Hash.new { |hash, row| hash[row] = [] }
      Engine.scan(order, @state[:seq], cells, history)
      order.rows.map { |row| cells[row]&.value } == expected
    end
  end
end
