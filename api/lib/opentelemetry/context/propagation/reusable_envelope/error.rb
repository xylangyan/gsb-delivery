# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # Details about a propagator that raised while injecting.
        class Error
          attr_reader :propagator, :exception

          def initialize(propagator:, exception:)
            @propagator = propagator
            @exception = exception
          end

          def source_name
            ReusableEnvelopeInjector.source_name(@propagator)
          end

          def message
            "#{source_name}: #{@exception.message}"
          end

          alias to_s message
        end
      end
    end
  end
end
