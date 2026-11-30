# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # @api private
        # One attempted delete from the staging carrier.
        Delete = Struct.new(:source, :key, keyword_init: true)
      end
    end
  end
end
