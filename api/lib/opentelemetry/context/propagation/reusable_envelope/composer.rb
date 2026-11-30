# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # Runs the propagators against a staging copy, checks conflicts and
        # protected headers, then commits the complete envelope in one step.
        #
        # @api private
        class Composer
          def initialize(carrier:, propagators:, fields:, protected_headers:, context:, setter:)
            @carrier = carrier
            @propagators = list_of(propagators)
            @previous_fields = normalize_fields(fields)
            @protected_headers = normalize_fields(protected_headers)
            @context = context
            @setter = setter
          end

          # @return [Result]
          def call
            return Result.failed(@carrier, errors: [invalid_carrier_error]) unless carrier_usable?

            original = snapshot(@carrier)
            staging = StagingCarrier.new(original)
            sources = @propagators.map { |propagator| [propagator, propagator_fields(propagator)] }
            scope = (@previous_fields + sources.flat_map(&:last)).uniq

            errors = run(sources, staging)
            return Result.failed(@carrier, errors: errors) unless errors.empty?

            violation = protected_violation(original, staging, scope)
            return Result.failed(@carrier, errors: [violation]) if violation

            conflicts = conflicts_in(staging.writes)
            return Result.failed(@carrier, conflicts: conflicts) unless conflicts.empty?

            apply(original, staging, scope)
            Result.new(carrier: @carrier, committed: true, headers: snapshot(@carrier).freeze)
          rescue StandardError => e
            Result.failed(@carrier, errors: [Error.new(propagator: self, exception: e)])
          end

          private

          def run(sources, staging)
            sources.filter_map do |propagator, _fields|
              next unless propagator.respond_to?(:inject)

              staging.current_source = propagator
              invoke(propagator, staging)
              nil
            rescue StandardError => e
              Error.new(propagator: propagator, exception: e)
            ensure
              staging.current_source = nil
            end
          end

          # Propagators normally take keyword arguments, but plain Ruby doubles
          # sometimes implement positional or carrier-only signatures. Accept all
          # of them without changing the propagator contract.
          def invoke(propagator, carrier)
            parameters = propagator.method(:inject).parameters
            positionals = parameters.count { |type, _name| %i[req opt].include?(type) }

            if keyword_inject?(parameters)
              propagator.inject(carrier, context: @context, setter: @setter)
            elsif positionals >= 3
              propagator.inject(carrier, @context, @setter)
            elsif positionals == 2
              propagator.inject(carrier, @context)
            else
              propagator.inject(carrier)
            end
          end

          def keyword_inject?(parameters)
            parameters.any? do |type, name|
              type == :keyrest || (%i[key keyreq].include?(type) && %i[context setter].include?(name))
            end
          end

          def conflicts_in(writes)
            writes.group_by { |write| normalize_key(write.key) }.filter_map do |field, field_writes|
              by_source = field_writes.group_by(&:source).transform_values(&:last)
              next if by_source.size < 2

              values = by_source.values.map { |write| write.value.to_s }.uniq
              next if values.size == 1

              Conflict.new(field: field, keys: by_source.values.map(&:key), sources: by_source.keys, values: values)
            end
          end

          def protected_violation(original, staging, scope)
            protected = @protected_headers.to_h { |header| [header, header] }
            return if protected.empty?

            touched = staging.writes.map(&:key) + staging.deletes.map(&:key)
            touched.concat(original.keys.select { |key| scope.include?(normalize_key(key)) })
            field = touched.map { |key| normalize_key(key) }.find { |key| protected.key?(key) }
            return unless field

            ProtectedHeaderError.new(field: field, protected_headers: @protected_headers)
          end

          def apply(original, staging, scope)
            final = original.dup
            written = staging.writes.group_by { |write| normalize_key(write.key) }

            scope.each do |field|
              next if written.key?(field)

              final.delete_if { |key, _value| normalize_key(key) == field }
            end

            written.each do |field, writes|
              final.delete_if { |key, _value| normalize_key(key) == field }
              key = writes.first.key
              final[key] = staging[key]
            end

            staging.deletes.each do |deletion|
              field = normalize_key(deletion.key)
              final.delete_if { |key, _value| normalize_key(key) == field }
            end

            commit(final)
          end

          def commit(final)
            if @carrier.respond_to?(:replace)
              @carrier.replace(final)
            elsif @carrier.respond_to?(:clear)
              @carrier.clear
              final.each { |key, value| @carrier[key] = value }
            else
              (@carrier.keys - final.keys).each { |key| @carrier.delete(key) if @carrier.respond_to?(:delete) }
              final.each { |key, value| @carrier[key] = value }
            end
          end

          def snapshot(carrier)
            keys = carrier.respond_to?(:keys) ? carrier.keys : []
            keys.each_with_object({}) { |key, memo| memo[key] = carrier[key] }
          end

          def carrier_usable?
            @carrier.respond_to?(:[]) && @carrier.respond_to?(:[]=) &&
              @carrier.respond_to?(:keys) && !@carrier.frozen?
          end

          def invalid_carrier_error
            Error.new(
              propagator: self,
              exception: ArgumentError.new("carrier must be a mutable hash-like object, got #{@carrier.class}")
            )
          end

          def propagator_fields(propagator)
            return [] unless propagator.respond_to?(:fields)

            normalize_fields(propagator.fields)
          rescue StandardError
            []
          end

          def normalize_fields(fields)
            return [] if fields.nil?
            return fields.keys if fields.is_a?(Hash)
            return fields.to_a if set_like?(fields)

            values = list_of(fields).flat_map do |field|
              if field.respond_to?(:fields)
                list_of(field.fields)
              elsif field.is_a?(String) && field.include?(',')
                field.split(',')
              else
                [field]
              end
            end
            values.compact.map { |field| normalize_key(field) }.uniq
          end

          def normalize_key(key)
            key.to_s.downcase(:ascii).strip
          end

          def list_of(value)
            return [] if value.nil?
            return value.to_a if set_like?(value)
            return value if value.is_a?(Array)

            [value]
          end

          def set_like?(value)
            defined?(Set) && value.is_a?(Set)
          end
        end
      end
    end
  end
end
