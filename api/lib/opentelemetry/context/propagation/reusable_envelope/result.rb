# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # The outcome of an injection attempt. A failed attempt never exposes
        # sendable headers or a credential.
        class Result
          attr_reader :carrier, :conflicts, :errors, :protected_headers

          class << self
            # @api private
            def failed(carrier, conflicts: [], errors: [], protected_headers: [])
              new(
                carrier: carrier,
                committed: false,
                headers: nil,
                conflicts: conflicts,
                errors: errors,
                protected_headers: protected_headers
              )
            end
          end

          def initialize(carrier:, committed:, headers:, conflicts: [], errors: [], protected_headers: [])
            @carrier = carrier
            @committed = committed
            @headers = headers
            @conflicts = conflicts.freeze
            @errors = errors.freeze
            @protected_headers = protected_headers.freeze
          end

          # @return [Boolean] whether the envelope can be sent
          def sendable?
            @committed
          end

          alias success? sendable?
          alias committed? sendable?
          alias deliverable? sendable?
          alias ok? sendable?

          def failure?
            !sendable?
          end

          # @return [Hash, nil] the complete header set, only when sendable
          def headers
            @headers if sendable?
          end

          # @return [Credential, nil] a sendable payload, only when sendable
          def credential
            return nil unless sendable?

            @credential ||= Credential.new(@headers, @carrier)
          end

          alias token credential
          alias payload credential

          # @return [Object] the envelope that was passed in
          def envelope
            @carrier
          end

          def error
            @errors.first
          end

          # @return [Conflict, nil]
          def conflict
            @conflicts.first
          end

          # @return [Hash<String, Conflict>] conflicts indexed by normalized field
          def conflicts_by_field
            @conflicts.to_h { |conflict| [conflict.field, conflict] }
          end

          def conflict_fields
            @conflicts.map(&:field)
          end

          def [](key)
            headers&.[](key)
          end

          def fetch(*args, &block)
            (headers || {}).fetch(*args, &block)
          end

          def key?(key)
            headers ? headers.key?(key) : false
          end

          alias include? key?
          alias has_key? key?

          def keys
            headers&.keys || []
          end

          def values
            headers&.values || []
          end

          def each(&block)
            (headers || {}).each(&block)
          end

          def to_h
            headers || {}
          end

          alias to_hash to_h

          def ==(other)
            return headers == other if other.is_a?(Hash)
            return super unless other.is_a?(Result)

            sendable? == other.sendable? && headers == other.headers
          end
        end
      end
    end
  end
end
