# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

module OpenTelemetry
  class Context
    module Propagation
      class ReusableEnvelopeInjector
        # @api private
        # A carrier copy that records every attempted write or delete.
        class StagingCarrier
          attr_accessor :current_source
          attr_reader :writes, :deletes

          def initialize(entries)
            @entries = entries.dup
            @writes = []
            @deletes = []
          end

          def [](key)
            @entries[key]
          end

          def []=(key, value)
            @writes << Write.new(source: @current_source, key: key, value: value)
            @entries[key] = value
          end

          def keys
            @entries.keys
          end

          def key?(key)
            @entries.key?(key)
          end

          alias include? key?
          alias has_key? key?

          def fetch(*args, &block)
            @entries.fetch(*args, &block)
          end

          def each(&block)
            @entries.each(&block)
          end

          alias each_pair each

          def delete(key)
            @deletes << Delete.new(source: @current_source, key: key)
            @entries.delete(key)
          end

          def delete_if
            @entries.keys.each do |key|
              next unless yield(key, @entries[key])

              @deletes << Delete.new(source: @current_source, key: key)
              @entries.delete(key)
            end
            self
          end

          def clear
            @entries.keys.each do |key|
              @deletes << Delete.new(source: @current_source, key: key)
            end
            @entries.clear
            self
          end

          def merge!(other)
            other.each { |key, value| self[key] = value }
            self
          end

          alias update merge!

          def replace(other)
            clear
            merge!(other)
          end

          def to_h
            @entries.dup
          end
        end
      end
    end
  end
end
