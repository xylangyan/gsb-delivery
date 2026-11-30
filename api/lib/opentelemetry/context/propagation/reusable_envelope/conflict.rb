# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # A header written by more than one propagator with different values.
        class Conflict < Hash
          attr_reader :field, :keys, :sources, :values

          def initialize(field:, keys:, sources:, values:)
            super()
            @field = field
            @keys = keys.freeze
            @sources = sources.freeze
            @values = values.freeze
            update(
              field: @field,
              keys: @keys,
              sources: @sources,
              source_names: source_names,
              values: @values
            )
          end

          # @return [Array<String>] the contributing propagator names
          def source_names
            @sources.map { |source| ReusableEnvelopeInjector.source_name(source) }
          end

          def to_s
            "#{@field} written by #{source_names.join(' and ')}"
          end
        end
      end
    end
  end
end
