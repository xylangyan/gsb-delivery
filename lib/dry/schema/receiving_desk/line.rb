# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # Immutable validation result of one packing-list line under one rule
      # version. Line instances are shared unchanged across revisions until
      # the line itself is withdrawn, changed, moved or switched to another
      # rule version.
      #
      # @api public
      class Line
        # @return [Object] fixed entry number
        attr_reader :entry

        # @return [String] supplier group
        attr_reader :group

        # @return [Object] ordering sequence number
        attr_reader :order

        # @return [Hash] original line fields
        attr_reader :fields

        # @return [String] rule version used for validation
        attr_reader :rule_version

        # @return [Hash] Dry::Schema error messages keyed by field
        attr_reader :errors

        # @return [Object, nil] converted box code when validation passed
        attr_reader :converted_code

        # @api private
        def initialize(entry:, group:, order:, fields:, rule_version:, valid:, errors:,
                       converted_code:)
          @entry = entry
          @group = group
          @order = order
          @fields = fields
          @rule_version = rule_version
          @valid = valid
          @errors = errors
          @converted_code = converted_code
          freeze
        end

        # @return [Boolean]
        #
        # @api public
        def valid?
          @valid
        end
      end
    end
  end
end
