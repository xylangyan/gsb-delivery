# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # @api private
        # One attempted write to the staging carrier.
        Write = Struct.new(:source, :key, :value, keyword_init: true)
      end
    end
  end
end
