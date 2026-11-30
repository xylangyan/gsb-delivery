# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'opentelemetry/error'

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # Raised by {#inject!} when a propagator attempts to change a protected
        # header.
        class ProtectedHeaderError < OpenTelemetry::Error
          attr_reader :field, :protected_headers

          def initialize(field:, protected_headers:)
            @field = field
            @protected_headers = protected_headers
            super("propagation would modify protected header #{field}")
          end
        end
      end
    end
  end
end
