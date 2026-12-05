# frozen_string_literal: true

module Dry
  module Transformer
    # A local, finite registry of concrete, versioned implementations.
    #
    # Implementations are keyed by the exact `[warehouse, name, version]`
    # identity. Lookups never fall back to another version of the same name.
    #
    # @example
    #   registry = Dry::Transformer::ImplementationRegistry.new
    #   registry.register(warehouse: "west", name: "rate", version: 1, fn: ->(x) { 2 * x })
    #
    #   registry.fetch(warehouse: "west", name: "rate", version: 1)
    #
    # @api public
    class ImplementationRegistry
      # @return [Hash{Array => Implementation}] The registered implementations
      attr_reader :implementations

      # @api public
      def initialize
        @implementations = {}
        @container = nil
      end

      # Register a concrete implementation
      #
      # @param [String] warehouse
      # @param [String] name
      # @param [Integer] version
      # @param [#call] fn
      #
      # @return [Implementation]
      #
      # @api public
      def register(warehouse:, name:, version:, fn:)
        implementation = Implementation.new(
          warehouse: warehouse, name: name, version: version, fn: fn
        )

        if @implementations.key?(implementation.identity)
          raise ImplementationAlreadyRegisteredError,
                "Implementation #{format_identity(implementation.identity)} is already registered"
        end

        @implementations[implementation.identity] = implementation
        @container&.register(implementation.registry_key, implementation)
        implementation
      end

      # Register an existing {Implementation}
      #
      # @param [Implementation] implementation
      #
      # @return [Implementation]
      #
      # @api public
      def add(implementation)
        register(**implementation.to_h.transform_keys(&:to_sym).merge(fn: implementation.fn))
      end

      # Fetch an implementation by its exact identity
      #
      # @raise [ImplementationNotFoundError] when the exact version is absent
      #
      # @return [Implementation]
      #
      # @api public
      def fetch(warehouse:, name:, version:)
        identity = [warehouse.to_s, name.to_s, Integer(version)]
        @implementations.fetch(identity) do
          raise ImplementationNotFoundError.new(identity)
        end
      end
      alias_method :[], :fetch

      # @return [Boolean]
      #
      # @api public
      def contain?(warehouse:, name:, version:)
        @implementations.key?([warehouse.to_s, name.to_s, Integer(version)])
      end

      # All registered versions for a warehouse/name pair
      #
      # @return [Array<Integer>]
      #
      # @api public
      def versions(warehouse:, name:)
        @implementations.values
          .select { |impl| impl.warehouse == warehouse.to_s && impl.name == name.to_s }
          .map(&:version)
          .sort
      end

      # Build a function invocation from an implementation identity
      #
      # This is the original-entry bridge: the returned object is a regular
      # {Dry::Transformer::Function} carrying the concrete implementation.
      #
      # @return [Dry::Transformer::Function]
      #
      # @api public
      def function(warehouse, name, version, *args)
        implementation = fetch(warehouse: warehouse, name: name, version: version)
        Function.new(implementation, args: args, name: implementation.registry_key)
      end
      alias_method :use, :function

      # A regular Dry::Transformer registry module exposing each implementation
      # under a stable key. Useful with `Dry::Transformer[container]` and pipes.
      #
      # @return [Module]
      #
      # @api public
      def container
        @container ||= Module.new do
          extend Dry::Transformer::Registry
        end.tap do |mod|
          @implementations.each_value do |implementation|
            mod.register(implementation.registry_key, implementation)
          end
        end
      end

      # @api private
      def format_identity(identity)
        warehouse, name, version = identity
        "#{warehouse}/#{name} v#{version}"
      end
    end
  end
end
