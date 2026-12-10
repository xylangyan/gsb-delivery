# frozen_string_literal: true

require 'hocon/handover/errors'
require 'hocon/handover/sheet'
require 'hocon/handover/change_order'
require 'hocon/handover/registry'
require 'hocon/handover/release'
require 'hocon/handover/engine'

module Hocon
  # Hocon::Handover models the two-shift collection-config handover described
  # in the handover sheets. It is intentionally independent of the HOCON
  # parser: the domain inputs are plain Ruby data (stage declarations, change
  # items, dispatch requests), so a handover can be driven from any source.
  module Handover
    module_function

    # Build an engine from plain data.
    #
    #   Hocon::Handover.build(
    #     previous: [{name:, ordinal:, source:, target:}, ...],
    #     current:  [...],
    #     changes:  [{id:, kind:, ref:, allowed:, fee:}, ...]
    #   )
    def build(previous:, current:, changes: [])
      registry = Registry.new(
        previous: Sheet.new(Registry::PREVIOUS, previous),
        current: Sheet.new(Registry::CURRENT, current)
      )
      Engine.new(registry, ChangeOrder.new(changes))
    end
  end
end
