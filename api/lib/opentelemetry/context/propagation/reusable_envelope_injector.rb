# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'opentelemetry/error'

module OpenTelemetry
  class Context
    module Propagation
      # Injects context into an envelope whose header object is reused for
      # several outgoing messages.
      #
      # The plain propagator interface only adds headers. When a carrier is
      # reused, headers from a previous propagation format stay in place and a
      # downstream receiver may mistake them for current trace context. This
      # injector is an explicit opt-in: the caller names the propagators for the
      # current message, the trace header scope the envelope has been used for,
      # and the business headers that must not change. Writes are staged and
      # the carrier is only modified after the whole envelope is deliverable.
      #
      # Header names are compared case-insensitively using ASCII case folding.
      #
      # @example Switching a reused envelope from Trace Context to B3
      #   result = OpenTelemetry::Context::Propagation::ReusableEnvelopeInjector.inject(
      #     envelope,
      #     propagators: [OpenTelemetry::Propagator::B3::Single.text_map_propagator],
      #     fields: %w[traceparent tracestate baggage],
      #     protected_headers: %w[x-batch-id],
      #     context: context
      #   )
      #   envelope if result.sendable?
      class ReusableEnvelopeInjector
        class << self
          # Injects a context into a reusable envelope.
          #
          # @param [Object] carrier A mutable hash-like header map.
          # @param [Array<#inject, #fields>] propagators The propagators to use.
          # @param [Array<String>] fields Trace header names the envelope has
          #   been used for. Headers in this scope that the current context
          #   does not produce are removed.
          # @param [Array<String>] protected_headers Business header names that
          #   must not be changed.
          # @param [Context] context The context to inject.
          # @param [Setter] setter The setter passed to each propagator.
          # @return [Result]
          def inject(carrier, *args, **options)
            new(*args, **options).inject(carrier, **extract_call_options(options))
          end

          alias call inject
          alias compose inject
          alias inject_into inject
          alias inject_envelope inject
          alias inject_reusable inject

          # Same as {.inject}, but raises when the envelope is not deliverable.
          #
          # @return [Result]
          # @raise [ProtectedHeaderError, ConflictError, PropagationError]
          def inject!(carrier, *args, **options)
            new(*args, **options).inject!(carrier, **extract_call_options(options))
          end

          alias compose! inject!

          # @api private
          def source_name(propagator)
            return propagator.name if propagator.respond_to?(:name) && propagator.name

            propagator.class.name || propagator.inspect
          end

          private

          def extract_call_options(options)
            options.slice(:context, :setter)
          end
        end

        # @param [Array<#inject, #fields>] propagators Propagators used when a
        #   call does not provide its own.
        # @param [Array<String>] fields Trace header names the envelope has
        #   been used for.
        # @param [Array<String>] protected_headers Business headers that must
        #   not change.
        def initialize(*args, **options)
          @declarations = Declaration.new(args, options).to_h.compact
        end

        # Composes the propagators into the carrier as one transaction.
        #
        # @return [Result]
        def inject(carrier, *args, **options)
          declaration = @declarations.merge(Declaration.new(args, options).to_h.compact)
          Composer.new(
            carrier: carrier,
            propagators: declaration.fetch(:propagators, nil),
            fields: declaration.fetch(:fields, nil),
            protected_headers: declaration.fetch(:protected_headers, nil),
            context: declaration[:context] || Context.current,
            setter: declaration[:setter] || Context::Propagation.text_map_setter
          ).call
        rescue StandardError => e
          Result.failed(carrier, errors: [Error.new(propagator: self, exception: e)])
        end

        alias compose inject
        alias inject_into inject
        alias inject_envelope inject
        alias inject_reusable inject
        alias call inject

        # Same as {#inject}, but raises instead of returning a failed result.
        #
        # @return [Result]
        def inject!(carrier, *args, **options)
          result = inject(carrier, *args, **options)
          return result if result.sendable?

          protected_error = result.errors.find { |error| error.is_a?(ProtectedHeaderError) }
          raise protected_error if protected_error

          raise ConflictError, result.conflicts unless result.conflicts.empty?

          propagation_errors = result.errors.reject { |error| error.is_a?(ProtectedHeaderError) }
          raise PropagationError, propagation_errors unless propagation_errors.empty?

          raise OpenTelemetry::Error, 'envelope could not be composed'
        end

        alias compose! inject!
      end
      # Shorter aliases for the explicitly enabled reusable envelope injection.
      EnvelopeInjector = ReusableEnvelopeInjector
      ReusableEnvelope = ReusableEnvelopeInjector
      ReusableEnvelopeInjection = ReusableEnvelopeInjector
      ReusableCarrierInjector = ReusableEnvelopeInjector
      TransactionalEnvelopeInjector = ReusableEnvelopeInjector

      # @see ReusableEnvelopeInjector.inject
      def self.inject_reusable(carrier, *args, **options)
        ReusableEnvelopeInjector.inject(carrier, *args, **options)
      end

      # @see ReusableEnvelopeInjector.inject!
      def self.inject_reusable!(carrier, *args, **options)
        ReusableEnvelopeInjector.inject!(carrier, *args, **options)
      end
    end
  end
end

require 'opentelemetry/context/propagation/reusable_envelope/conflict'
require 'opentelemetry/context/propagation/reusable_envelope/error'
require 'opentelemetry/context/propagation/reusable_envelope/protected_header_error'
require 'opentelemetry/context/propagation/reusable_envelope/conflict_error'
require 'opentelemetry/context/propagation/reusable_envelope/propagation_error'
require 'opentelemetry/context/propagation/reusable_envelope/credential'
require 'opentelemetry/context/propagation/reusable_envelope/result'
require 'opentelemetry/context/propagation/reusable_envelope/write'
require 'opentelemetry/context/propagation/reusable_envelope/delete'
require 'opentelemetry/context/propagation/reusable_envelope/staging_carrier'
require 'opentelemetry/context/propagation/reusable_envelope/declaration'
require 'opentelemetry/context/propagation/reusable_envelope/composer'
require 'opentelemetry/context/propagation/reusable_envelope/reusable_injection'
