# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # Normalizes the several accepted ways to declare propagators, the
        # envelope's trace field scope, and protected business headers.
        #
        # @api private
        class Declaration
          PROPAGATOR_KEYS = %i[
            propagators propagator injectors injector formats format using
            current_propagators envelope_propagators trace_propagators
          ].freeze
          FIELD_KEYS = %i[
            fields previous_fields prior_fields used_fields previously_used_fields
            trace_fields previous_trace_fields field_scope scope trace_field_scope
            historical_fields stale_fields envelope_fields tracking_fields
            previous prior used previously previous_propagators prior_propagators
            used_propagators previous_trace_propagators trace_context_fields
          ].freeze
          PROTECTED_KEYS = %i[
            protected_headers protected_fields protected_business_headers
            business_headers immutable_headers reserved_headers keep_headers protected
            protected_business business immutable readonly_headers read_only_headers
            untouchable_headers
          ].freeze
          CALL_KEYS = %i[context setter].freeze

          def initialize(args, options)
            @args = args
            @options = options
          end

          # @return [Hash{Symbol => Object}]
          def to_h
            declaration = {}
            header_lists = []

            @args.each do |arg|
              if arg.is_a?(Hash)
                declaration.merge!(arg)
              elsif header_list?(arg)
                header_lists << arg
              elsif propagator_value?(arg)
                declaration[:propagators] = arg
              end
            end

            declaration[:fields] ||= header_lists[0]
            declaration[:protected_headers] ||= header_lists[1]
            declaration.merge!(@options)

            normalize_aliases(declaration)
          end

          private

          def normalize_aliases(declaration)
            declaration.each_with_object({}) do |(key, value), memo|
              symbol = key.respond_to?(:to_sym) ? key.to_sym : key
              if PROPAGATOR_KEYS.include?(symbol)
                memo[:propagators] = value
              elsif FIELD_KEYS.include?(symbol)
                memo[:fields] = value
              elsif PROTECTED_KEYS.include?(symbol)
                memo[:protected_headers] = value
              elsif CALL_KEYS.include?(symbol)
                memo[symbol] = value
              end
            end
          end

          def propagator_value?(value)
            return true if value.respond_to?(:inject)
            return false if value.is_a?(String) || value.is_a?(Symbol)

            propagator_list?(value)
          end

          def propagator_list?(value)
            value.is_a?(Array) && !value.empty? && value.all? { |item| item.respond_to?(:inject) }
          end

          def header_list?(value)
            return true if value.is_a?(String) || value.is_a?(Symbol)
            return false unless value.is_a?(Array)

            value.all? { |item| item.is_a?(String) || item.is_a?(Symbol) }
          end
        end
      end
    end
  end
end
