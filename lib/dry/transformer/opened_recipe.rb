# frozen_string_literal: true

module Dry
  module Transformer
    # A recipe reopened against a concrete implementation registry.
    #
    # Reopening validates every usage by exact identity and compiles the
    # recipe into a regular callable pipeline. Each run records the
    # implementation identity that was actually invoked, including
    # implementations passed as arguments to other implementations.
    #
    # @api public
    class OpenedRecipe
      RunResult = Struct.new(:output, :calls, keyword_init: true) do
        def to_h
          {"output" => output, "calls" => calls}
        end
      end

      # @return [Recipe]
      attr_reader :recipe

      # @return [ImplementationRegistry]
      attr_reader :registry

      # @return [Array<Hash>] Calls recorded by the most recent run
      attr_reader :calls

      # @api private
      def initialize(recipe, registry)
        @recipe = recipe
        @registry = registry
        @calls = []
      end

      # Run the reopened pipeline with a value
      #
      # @param [Object] value
      #
      # @return [RunResult] the output and the recorded calls
      #
      # @api public
      def run(value)
        @calls = []
        output = to_function.call(value)
        RunResult.new(output: output, calls: calls.dup)
      end

      # Run and return only the output
      #
      # @api public
      def call(value)
        run(value).output
      end

      # @return [Dry::Transformer::Function, Dry::Transformer::Composite] the compiled pipeline
      #
      # @api public
      def to_function
        compile(recipe.root)
      end

      # The callable compiled pipeline
      #
      # @return [Proc]
      #
      # @api public
      def to_proc
        pipeline = to_function
        proc { |value| pipeline.call(value) }
      end

      # @api private
      def inspect
        "#<#{self.class.name} usages=#{recipe.usages.size}>"
      end

      private

      def compile(node)
        case node["type"]
        when "seq"
          node["steps"].map { |step| compile(step) }.reduce(:>>)
        when "fn"
          Function.new(recorded(node), args: node["args"].map { |arg| argument(arg) })
        else
          raise RecipeFormatError, "Unknown recipe node type #{node["type"].inspect}"
        end
      end

      def argument(node)
        case node["type"]
        when "value"
          decode_value(node["content"])
        when "fn"
          Function.new(recorded(node), args: node["args"].map { |arg| argument(arg) })
        when "seq"
          compile(node)
        else
          raise RecipeFormatError, "Unknown argument node type #{node["type"].inspect}"
        end
      end

      def recorded(node)
        implementation = fetch(node)
        usage_id = node["usage"]
        opened = self

        recorder = proc do |*args, **kwargs, &block|
          opened.send(:record, usage_id, implementation)
          if kwargs.empty?
            implementation.call(*args, &block)
          else
            implementation.call(*args, **kwargs, &block)
          end
        end
        recorder.define_singleton_method(:implementation) { implementation }
        recorder.define_singleton_method(:usage_id) { usage_id }
        recorder
      end

      # @api private
      def record(usage_id, implementation)
        @calls << {
          "usage" => usage_id,
          "warehouse" => implementation.warehouse,
          "name" => implementation.name,
          "version" => implementation.version
        }
      end

      def fetch(node)
        registry.fetch(
          warehouse: node["warehouse"],
          name: node["name"],
          version: node["version"]
        )
      end

      def decode_value(content)
        case content["kind"]
        when "null" then nil
        when "boolean" then content["value"]
        when "integer" then content["value"]
        when "float" then content["value"]
        when "string" then content["value"]
        when "symbol" then content["value"].to_sym
        when "array"
          content["items"].map { |item| decode_value(item) }
        when "map"
          content["entries"].each_with_object({}) do |(key, value), hash|
            hash[decode_value(key)] = decode_value(value)
          end
        else
          raise RecipeFormatError, "Unknown value kind #{content["kind"].inspect}"
        end
      end
    end
  end
end
