# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # A hash-like view of a successfully composed envelope.
        class Credential < Hash
          attr_reader :carrier

          def initialize(headers, carrier)
            super()
            update(headers)
            @carrier = carrier
            freeze
          end
        end

      end
    end
  end
end
