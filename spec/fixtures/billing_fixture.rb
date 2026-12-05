# frozen_string_literal: true

module Dry
  module Transformer
    module Specs
      # Two-warehouse fixture mirroring the Dry Transformer billing snippet.
      #
      # East warehouse `rate` v1 does `x + 1`. West warehouse `rate` v1 does
      # `2x`, and west `rate` v2 does `x + 3`.
      #
      # The ledger `field` implementation takes a record, a field key, a `rate`
      # function parameter, and an ordinary argument that looks like a function
      # record (an array). The ordinary argument is always handed to the
      # registered implementation verbatim.
      module BillingFixture
        WAREHOUSE_EAST = "east"
        WAREHOUSE_WEST = "west"
        WAREHOUSE_LEDGER = "ledger"
        RATE = "rate"
        FIELD = "field"

        FUNCTION_LIKE = [
          {"warehouse" => "west", "name" => "rate", "version" => 1}
        ].freeze

        def self.registry(log: [])
          registry = ImplementationRegistry.new

          registry.register(
            warehouse: WAREHOUSE_EAST, name: RATE, version: 1,
            fn: ->(value) { value + 1 }
          )
          registry.register(
            warehouse: WAREHOUSE_WEST, name: RATE, version: 1,
            fn: ->(value) { 2 * value }
          )
          registry.register(
            warehouse: WAREHOUSE_WEST, name: RATE, version: 2,
            fn: ->(value) { value + 3 }
          )
          registry.register(
            warehouse: WAREHOUSE_LEDGER, name: FIELD, version: 1,
            fn: ->(record, key, rate, function_like) {
              log << {
                value: record.fetch(:value),
                key: key,
                rate: rate,
                function_like: function_like
              }
              record.merge(key => rate.call(record.fetch(:value)))
            }
          )

          registry
        end

        # Build the pipeline through the original entry: an explicitly
        # constructed Dry::Transformer call.
        #
        # @return [Array(Dry::Transformer::Function, Hash)]
        #   the pipeline and the function object shared by the two west usages
        def self.pipeline(registry)
          rate_east = registry.function(WAREHOUSE_EAST, RATE, 1)
          west_rate = registry.function(WAREHOUSE_WEST, RATE, 1)

          east_field =
            registry.function(WAREHOUSE_LEDGER, FIELD, 1, :east_field, rate_east, FUNCTION_LIKE)
          west_field =
            registry.function(WAREHOUSE_LEDGER, FIELD, 1, :west_field, west_rate, FUNCTION_LIKE)
          shared_field =
            registry.function(WAREHOUSE_LEDGER, FIELD, 1, :shared_field, west_rate, FUNCTION_LIKE)

          pipeline = east_field >> west_field >> shared_field

          [pipeline, {"shared_rate" => west_rate}]
        end

        def self.input(value)
          {value: value}
        end
      end
    end
  end
end
