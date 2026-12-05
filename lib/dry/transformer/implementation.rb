# frozen_string_literal: true

module Dry
  module Transformer
    # A concrete, versioned implementation of a transformation function.
    #
    # Implementations carry the stable identity used by {Recipe}: a warehouse
    # ("仓别"), a name and a version. The identity - not the callable itself -
    # is what gets written to a recipe file.
    #
    # @example
    #   implementation = Implementation.new(
    #     warehouse: "east",
    #     name: "rate",
    #     version: 1,
    #     fn: ->(value) { value + 1 }
    #   )
    #
    #   implementation.call(3) # => 4
    #
    # @api public
    class Implementation
      # @return [String] The warehouse the implementation belongs to
      attr_reader :warehouse

      # @return [String] The function name, shared by all its versions
      attr_reader :name

      # @return [Integer] The version of the implementation
      attr_reader :version

      # @return [#call] The wrapped callable
      attr_reader :fn

      # @api private
      def initialize(warehouse:, name:, version:, fn:)
        @warehouse = warehouse.to_s.freeze
        @name = name.to_s.freeze
        @version = Integer(version)
        @fn = fn

        raise ArgumentError, "fn must respond to #call" unless @fn.respond_to?(:call)

        freeze
      end

      # Call the wrapped implementation
      #
      # @param [Array<Object>] args
      #
      # @return [Object]
      #
      # @alias []
      #
      # @api public
      def call(*args, **kwargs, &block)
        if kwargs.empty?
          fn.call(*args, &block)
        else
          fn.call(*args, **kwargs, &block)
        end
      end
      alias_method :[], :call

      # @return [Array<String, String, Integer>] The stable identity
      #
      # @api public
      def identity
        [warehouse, name, version]
      end

      # @return [Symbol] A stable key for use in a regular Registry container
      #
      # @api public
      def registry_key
        :"#{warehouse}__#{name}__v#{version}"
      end

      # @return [Hash] A JSON-safe identity representation
      #
      # @api public
      def to_h
        {"warehouse" => warehouse, "name" => name, "version" => version}
      end

      # @return [Proc]
      #
      # @api public
      def to_proc
        proc { |*args, **kwargs| kwargs.empty? ? call(*args) : call(*args, **kwargs) }
      end

      # @api public
      def ==(other)
        return false unless other.is_a?(self.class)

        identity == other.identity
      end
      alias_method :eql?, :==

      # @api public
      def hash
        identity.hash
      end

      # @api public
      def inspect
        "#<#{self.class.name} #{warehouse}/#{name} v#{version}>"
      end
    end
  end
end
