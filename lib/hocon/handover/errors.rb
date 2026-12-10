# frozen_string_literal: true

module Hocon
  module Handover
    # Base error for everything raised by the handover engine.
    class HandoverError < StandardError; end

    # Raised while building a handover sheet when its declarations are not
    # internally consistent (unknown names, dangling references, duplicate
    # ordinals, etc.).
    class SheetError < HandoverError; end

    # Raised when a change order references a station, value or position that
    # cannot be reconciled with either reopened sheet.
    class ChangeOrderError < HandoverError; end

    # Raised when a dispatch cannot be delivered to the required terminal
    # (wrong station, loop, missing sign-off, unreachable terminal).
    class DispatchError < HandoverError
      attr_reader :history

      def initialize(message, history = nil)
        super(message)
        @history = history
      end
    end

    # Raised when no finished result is usable by both shifts. The raised
    # error carries every traceable conflict and the evidence behind it.
    class TenderConflict < HandoverError
      attr_reader :conflicts, :retained_version

      def initialize(message, conflicts:, retained_version:)
        super(message)
        @conflicts = conflicts
        @retained_version = retained_version
      end
    end
  end
end
