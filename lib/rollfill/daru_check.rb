# frozen_string_literal: true

module Rollfill
  # Cross-check against the existing single-shot Daru behavior.
  #
  # Daru::Vector#rolling_fillna! seeds the carry at 0, walks the whole vector
  # in the chosen direction, replaces every missing cell with the carry and
  # refreshes the carry at every valid cell. The ledger's Engine applies the
  # same rule per ticket over a bounded range, so a ticket executed against a
  # visible supply array must match one Daru single shot exactly.
  module DaruCheck
    module_function

    # Plain mirror of Daru::Vector#rolling_fillna! on an array of values/nils.
    def rolling_fillna(values, direction = :forward)
      output = values.dup
      carry = 0
      indices =
        if direction == FillOrder::FORWARD
          (0...output.size).to_a
        else
          (output.size - 1).downto(0).to_a
        end

      indices.each do |index|
        if Engine.missing?(output[index])
          output[index] = carry
        else
          carry = output[index]
        end
      end
      output
    end

    # What one ticket would see as its input array at execution time:
    # already-filled cells as values, still-missing cells as nil.
    def visible_supply(order, cells)
      order.rows.map { |row| cells[row]&.value }
    end
  end
end
