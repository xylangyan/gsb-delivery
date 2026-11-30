# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      # Adds reusable envelope injection entry points to a propagator. Prepending
      # this module is what makes the behavior explicit: a plain +inject+ call
      # without reuse options keeps its additive behavior.
      module ReusableInjection
        REUSE_FLAGS = %i[reusable reuse_envelope reusable_envelope envelope_injection].freeze
        REUSE_KEYS = (
          REUSE_FLAGS + %i[
            fields previous_fields prior_fields used_fields trace_fields
            field_scope scope protected protected_headers protected_fields
            protected_business_headers business_headers immutable_headers
          ]
        ).freeze
        private_constant :REUSE_FLAGS, :REUSE_KEYS

        # Keeps the immediate injection path untouched unless the caller asks
        # for reusable envelope composition explicitly.
        #
        # @return [Object, ReusableEnvelopeInjector::Result]
        def inject(carrier, context: Context.current, setter: Context::Propagation.text_map_setter, **options)
          return super(carrier, context: context, setter: setter) if options.empty?
          return inject_reusable(carrier, context: context, setter: setter, **options) if reuse_requested?(options)

          super(carrier, context: context, setter: setter, **options)
        end

        # Composes this propagator into a reused envelope.
        #
        # @param [Object] carrier A mutable hash-like header map.
        # @param [Array<String>] fields Trace header names the envelope has
        #   been used for. Defaults to this propagator's +fields+.
        # @param [Array<String>] protected_headers Business headers that must
        #   not change.
        # @return [ReusableEnvelopeInjector::Result]
        def inject_reusable(carrier, **options)
          ReusableEnvelopeInjector.inject(carrier, **reusable_options(options))
        end

        alias compose_reusable inject_reusable
        alias reusable_inject inject_reusable
        alias inject_envelope inject_reusable

        # Same as {#inject_reusable}, but raises when the envelope is not
        # deliverable.
        #
        # @return [ReusableEnvelopeInjector::Result]
        def inject_reusable!(carrier, **options)
          ReusableEnvelopeInjector.inject!(carrier, **reusable_options(options))
        end

        alias compose_reusable! inject_reusable!

        private

        def reusable_options(options)
          options = options.dup
          REUSE_FLAGS.each { |flag| options.delete(flag) }
          options[:propagators] ||= [self]
          options[:fields] = fields unless options.key?(:fields)
          options
        end

        def reuse_requested?(options)
          options.any? do |key, value|
            next true if value == true && REUSE_FLAGS.include?(key)

            REUSE_KEYS.include?(key)
          end
        end
      end
    end
  end
end
