# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'opentelemetry/error'

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # Raised by {#inject!} when propagators write different values to one
        # normalized header name.
        class ConflictError < OpenTelemetry::Error
          attr_reader :conflicts

          def initialize(conflicts)
            @conflicts = conflicts
            super("propagators produced conflicting headers: #{conflicts.map(&:to_s).join(', ')}")
          end

          def field
            @conflicts.first&.field
          end

          def keys
            @conflicts.flat_map(&:keys)
          end

          def sources
            @conflicts.flat_map(&:sources)
          end

          def source_names
            @conflicts.flat_map(&:source_names)
          end

          def values
            @conflicts.flat_map(&:values)
          end

          def to_h
            { conflicts: @conflicts.map(&:to_h) }
          end
        end
      end
    end
  end
end
