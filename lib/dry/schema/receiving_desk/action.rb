# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # One indexed change applied while deriving a revision: remove the old
      # order/code membership of +entry+ and, unless it is a withdrawal, insert
      # the rebuilt {Line}.
      #
      # @api private
      class Action
        # @return [Object] fixed entry number
        attr_reader :entry

        # @return [Object, nil] sequence number held before the correction
        attr_reader :old_order

        # @return [Line, nil] line held before the correction
        attr_reader :old_line

        # @return [Line, nil] rebuilt line, or +nil+ for a withdrawal
        attr_reader :line

        # @api private
        def initialize(entry:, old_order:, old_line:, line:)
          @entry = entry
          @old_order = old_order
          @old_line = old_line
          @line = line
          freeze
        end

        # @return [Boolean]
        #
        # @api private
        def withdraw?
          @line.nil?
        end
      end
    end
  end
end
