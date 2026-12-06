# frozen_string_literal: true

module Errata
  class Error < StandardError; end

  # A pinned field start / range end / record end would move, or the record
  # would change length. The tape layout forbids that, so the chosen variant
  # combination is not feasible.
  class InfeasibleLayout < Error; end

  # A real MARC21 length/offset slot (4 or 5 digits) cannot hold the value.
  # We never zero the slot and never move another record to paper over it.
  class SlotOverflow < Error; end

  class SheetError < Error; end
  class TargetError < Error; end
end
