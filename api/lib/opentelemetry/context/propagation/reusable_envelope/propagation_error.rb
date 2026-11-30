# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'opentelemetry/error'

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # Raised by {#inject!} when a propagator raises while writing.
        class PropagationError < OpenTelemetry::Error
          attr_reader :errors

          def initialize(errors)
            @errors = errors
            super(errors.map(&:message).join(', '))
          end
        end
      end
    end
  end
end
