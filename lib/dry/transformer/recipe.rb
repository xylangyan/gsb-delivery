# frozen_string_literal: true

require "json"

module Dry
  module Transformer
    # A serializable, reopenable description of a pipeline built from
    # registered implementations.
    #
    # A recipe stores only stable implementation identities
    # (`warehouse`/`name`/`version`) plus ordinary argument values. It never
    # stores Ruby procs, and it never brings in code of its own: reopening a
    # recipe resolves every usage against an {ImplementationRegistry}.
    #
    # Every concrete function invocation is a *usage*. Usages are identified
    # by a stable `usage` id, so two usages that happen to reference the same
    # function object remain independently addressable.
    #
    # @example
    #   registry = Dry::Transformer::ImplementationRegistry.new
    #   registry.register(warehouse: "east", name: "rate", version: 1, fn: ->(x) { x + 1 })
    #   registry.register(warehouse: "west", name: "rate", version: 1, fn: ->(x) { 2 * x })
    #
    #   east = registry.function("east", "rate", 1)
    #   west = registry.function("west", "rate", 1)
    #
    #   recipe = Dry::Transformer::Recipe.build(east >> west)
    #   recipe.save("pipeline.json")
    #
    #   opened = Dry::Transformer::Recipe.load("pipeline.json").reopen(registry)
    #   opened.run(3).output # => 8
    #
    # @api public
    class Recipe
      FORMAT = "dry-transformer-recipe"
      FORMAT_VERSION = 1

      Usage = Struct.new(:id, :warehouse, :name, :version, :path, keyword_init: true) do
        def identity
          [warehouse, name, version]
        end

        def to_h
          {
            "id" => id,
            "warehouse" => warehouse,
            "name" => name,
            "version" => version,
            "path" => path
          }
        end
      end

      # @return [Hash] The canonical root node
      attr_reader :root

      # @return [Array<Usage>]
      attr_reader :usages

      # Build a recipe from an explicitly constructed Dry::Transformer call
      #
      # Accepts a registered implementation, a {Function}, a {Composite}, a
      # {Pipe} instance, or an array of functions to be composed in order.
      #
      # @param [Dry::Transformer::Implementation,
      #   Dry::Transformer::Function, Dry::Transformer::Composite,
      #   Dry::Transformer::Pipe, Array] source
      #
      # @return [Recipe]
      #
      # @api public
      def self.build(source)
        Builder.new.call(source)
      end

      # Parse a recipe from a JSON string
      #
      # @param [String] json
      #
      # @return [Recipe]
      #
      # @api public
      def self.from_json(json)
        from_h(JSON.parse(json))
      end

      # Load a recipe from a JSON file
      #
      # @param [String, Pathname] path
      #
      # @return [Recipe]
      #
      # @api public
      def self.load(path)
        from_json(File.read(path))
      end

      # Build a recipe from a decoded hash
      #
      # @param [Hash] data
      #
      # @return [Recipe]
      #
      # @api public
      def self.from_h(data)
        unless data.is_a?(Hash) && data["format"] == FORMAT
          raise RecipeFormatError, "Not a #{FORMAT} document"
        end

        unless data["format_version"] == FORMAT_VERSION
          raise RecipeFormatError,
                "Unsupported recipe format version #{data["format_version"].inspect}"
        end

        root = data["root"]
        unless root.is_a?(Hash)
          raise RecipeFormatError, "Recipe is missing its root node"
        end

        new(root, usages: data["usages"])
      end

      # @api private
      def self.format_path(path)
        path && !path.empty? ? path : "root"
      end

      # @api private
      def initialize(root, usages: nil)
        @root = deep_copy(root)
        @usages = Array(usages).map { |usage| usage_from_h(usage) }.freeze
        freeze
      end

      # @return [Array<Usage>]
      #
      # @api public
      def usage_list
        usages
      end

      # Find a usage by its stable id
      #
      # @param [String, Symbol] id
      #
      # @return [Usage, nil]
      #
      # @api public
      def usage(id)
        usages.find { |candidate| candidate.id == id.to_s }
      end

      # Serialize the recipe to a JSON string
      #
      # @return [String]
      #
      # @api public
      def to_json(*_args)
        JSON.generate(to_h)
      end

      # Write the recipe to a file
      #
      # @param [String, Pathname] path
      #
      # @return [String] the path
      #
      # @api public
      def save(path)
        File.write(path, to_json)
        path
      end

      # @return [Hash]
      #
      # @api public
      def to_h
        {
          "format" => FORMAT,
          "format_version" => FORMAT_VERSION,
          "root" => deep_copy(root),
          "usages" => usages.map(&:to_h)
        }
      end

      # Reopen the recipe against a local implementation registry
      #
      # Every usage is resolved by its exact identity. Missing versions raise
      # {MissingImplementationError} naming the usage; they are never replaced
      # by a current version of the same name.
      #
      # @param [ImplementationRegistry] registry
      #
      # @return [OpenedRecipe]
      #
      # @api public
      def reopen(registry)
        missing = missing_implementations(registry)
        unless missing.empty?
          usage_id, identity = missing.first
          usage = self.usage(usage_id)
          raise MissingImplementationError.new(identity, usage&.path || usage_id)
        end

        OpenedRecipe.new(self, registry)
      end

      # List usages whose exact implementation is absent from the registry
      #
      # @param [ImplementationRegistry] registry
      #
      # @return [Array<(String, Array)>] usage ids and identities
      #
      # @api public
      def missing_implementations(registry)
        usages.filter_map do |usage|
          next if registry.contain?(
            warehouse: usage.warehouse, name: usage.name, version: usage.version
          )

          [usage.id, usage.identity]
        end
      end

      # Produce a corrected recipe.
      #
      # Exactly one usage is switched, and only to a version present in the
      # approved list. The receiver is left untouched, so two usages that
      # shared a function object are not both changed.
      #
      # @param [String, Symbol, Usage] usage the usage id to revise
      # @param [Array] approve the approved replacement identities
      # @param [Hash, Array, Implementation, nil] to the exact target identity
      #
      # @return [Recipe] a new recipe
      #
      # @api public
      def revise(usage, approve: nil, approved: nil, to: nil)
        approved = approve || approved
        usage = self.usage(usage.is_a?(Usage) ? usage.id : usage)

        raise UnknownUsageError, "No recipe usage #{usage.inspect}" unless usage
        raise UnapprovedRevisionError, "An approved list is required" if approved.nil?

        candidates = normalize_approved(approved)
        target = select_target(usage, candidates, to)

        new_root = deep_copy(root)
        replace_usage(new_root, usage.id, target)

        self.class.new(new_root, usages: revised_usages(usage.id, target))
      end

      # @api private
      def ==(other)
        return false unless other.is_a?(self.class)

        to_h == other.to_h
      end
      alias_method :eql?, :==

      # @api private
      def inspect
        "#<#{self.class.name} usages=#{usages.size}>"
      end

      # @api private
      def deep_copy(object)
        case object
        when Hash
          object.each_with_object({}) do |(key, value), copy|
            copy[deep_copy(key)] = deep_copy(value)
          end
        when Array
          object.map { |item| deep_copy(item) }
        else
          object
        end
      end

      private

      def usage_from_h(usage)
        return usage if usage.is_a?(Usage)

        unless usage.is_a?(Hash)
          raise RecipeFormatError, "Invalid usage entry #{usage.inspect}"
        end

        Usage.new(
          id: usage.fetch("id"),
          warehouse: usage.fetch("warehouse"),
          name: usage.fetch("name"),
          version: Integer(usage.fetch("version")),
          path: usage["path"]
        )
      rescue KeyError => error
        raise RecipeFormatError, "Invalid usage entry: #{error.message}"
      end

      def normalize_approved(approved)
        case approved
        when Implementation
          [normalize_identity(approved)]
        when Hash
          [normalize_identity(approved)]
        when Array
          if approved.size == 3 && approved.all? { |part| !part.is_a?(Array) && !part.is_a?(Hash) }
            [normalize_identity(approved)]
          else
            approved.map { |entry| normalize_identity(entry) }
          end
        else
          raise UnapprovedRevisionError, "Invalid approved list #{approved.inspect}"
        end
      end

      def normalize_identity(entry)
        case entry
        when Implementation
          [entry.warehouse, entry.name, entry.version]
        when Array
          warehouse, name, version = entry
          [warehouse.to_s, name.to_s, Integer(version)]
        when Hash
          warehouse = entry["warehouse"] || entry[:warehouse]
          name = entry["name"] || entry[:name]
          version = entry["version"] || entry[:version]
          [warehouse.to_s, name.to_s, Integer(version)]
        else
          raise UnapprovedRevisionError, "Invalid approved identity #{entry.inspect}"
        end
      rescue TypeError, ArgumentError
        raise UnapprovedRevisionError, "Invalid approved identity #{entry.inspect}"
      end

      def select_target(usage, candidates, explicit)
        matching = candidates.select do |warehouse, name, version|
          warehouse == usage.warehouse && name == usage.name && version != usage.version
        end

        if explicit
          target = normalize_identity(explicit)
          unless candidates.include?(target)
            raise UnapprovedRevisionError,
                  "Target #{format_identity(target)} is not in the approved list"
          end
          unless target[0] == usage.warehouse && target[1] == usage.name
            raise UnapprovedRevisionError,
                  "Target #{format_identity(target)} does not match " \
                  "usage #{format_identity(usage.identity)}"
          end
          return target
        end

        case matching.size
        when 0
          raise UnapprovedRevisionError,
                "No approved replacement for usage #{usage.id} (#{format_identity(usage.identity)})"
        when 1
          matching.first
        else
          raise UnapprovedRevisionError,
                "More than one approved replacement for usage #{usage.id}; pass `to:`"
        end
      end

      def replace_usage(node, usage_id, target)
        walk(node) do |candidate|
          next unless candidate["type"] == "fn" && candidate["usage"] == usage_id

          candidate["warehouse"], candidate["name"], candidate["version"] = target
        end
      end

      def walk(node, &block)
        yield node

        case node["type"]
        when "seq"
          Array(node["steps"]).each { |step| walk(step, &block) }
        when "fn"
          Array(node["args"]).each { |arg| walk(arg, &block) }
        end
      end

      def revised_usages(usage_id, target)
        usages.map do |usage|
          if usage.id == usage_id
            Usage.new(
              id: usage.id,
              warehouse: target[0],
              name: target[1],
              version: target[2],
              path: usage.path
            )
          else
            usage
          end
        end
      end

      def format_identity(identity)
        warehouse, name, version = identity
        "#{warehouse}/#{name} v#{version}"
      end

      # @api private
      class Builder
        def initialize
          @usages = []
          @counter = 0
        end

        def call(source)
          source = source.transproc if pipe?(source)
          source = compose_array(source) if source.is_a?(Array)

          node = build(source, path: "root")
          unless %w[fn seq].include?(node["type"])
            raise UnsupportedRecipeArgumentError,
                  "A recipe root must be a registered function or a composition"
          end

          Recipe.new(node, usages: @usages)
        end

        private

        def pipe?(source)
          !source.is_a?(Function) && !source.is_a?(Composite) &&
            !source.is_a?(Implementation) && source.respond_to?(:transproc)
        end

        def compose_array(source)
          functions = source
          registered = ->(fn) {
            fn.is_a?(Function) || fn.is_a?(Composite) || fn.is_a?(Implementation)
          }

          if functions.empty? || !functions.all?(&registered)
            raise UnsupportedRecipeArgumentError,
                  "A recipe sequence must contain registered functions"
          end

          functions.map { |fn| fn.is_a?(Implementation) ? Function.new(fn) : fn }.reduce(:>>)
        end

        def build(object, path:)
          case object
          when Composite
            sequence(object, path: path)
          when Implementation
            invocation(object, [], step_path: path)
          when Function
            function(object, path: path)
          else
            if raw_value?(object)
              value_node(object, path: path)
            else
              raise UnsupportedRecipeArgumentError,
                    "Cannot build a recipe from #{object.inspect}"
            end
          end
        end

        def function(function, path:)
          fn = function.fn

          case fn
          when Implementation
            return invocation(fn, function.args, step_path: path)
          when Composite
            unless function.args.empty?
              raise UnsupportedRecipeArgumentError,
                    "A composed function cannot carry curried arguments"
            end
            return sequence(fn, path: path)
          when Function
            unless function.args.empty?
              raise UnsupportedRecipeArgumentError,
                    "A wrapped function cannot carry curried arguments"
            end
            return function(fn, path: path)
          end

          raise UnsupportedRecipeArgumentError,
                "Function #{function.name.inspect} is not a registered implementation"
        end

        def sequence(composite, path:)
          steps = []

          flatten(composite).each_with_index do |step, index|
            steps << build(step, path: "#{path}.steps[#{index}]")
          end

          {"type" => "seq", "steps" => steps}
        end

        def flatten(composite)
          if composite.is_a?(Composite)
            [*flatten(composite.left), *flatten(composite.right)]
          else
            [composite]
          end
        end

        def invocation(implementation, args, step_path:)
          id = next_id
          usage = Usage.new(
            id: id,
            warehouse: implementation.warehouse,
            name: implementation.name,
            version: implementation.version,
            path: step_path
          )
          @usages << usage

          {
            "type" => "fn",
            "usage" => id,
            "warehouse" => implementation.warehouse,
            "name" => implementation.name,
            "version" => implementation.version,
            "args" => args.each_with_index.map { |arg, index|
              build_arg(arg, path: "#{step_path}.args[#{index}]")
            }
          }
        end

        def build_arg(object, path:)
          case object
          when Composite, Function, Implementation
            build(object, path: path)
          else
            unless raw_value?(object)
              raise UnsupportedRecipeArgumentError,
                    "Unsupported argument at #{path}: #{object.inspect}"
            end

            value_node(object, path: path)
          end
        end

        def value_node(object, path:)
          {"type" => "value", "content" => encode_value(object, path: path)}
        end

        def encode_value(object, path:)
          case object
          when nil
            {"kind" => "null"}
          when true, false
            {"kind" => "boolean", "value" => object}
          when Integer
            {"kind" => "integer", "value" => object}
          when Float
            unless object.finite?
              raise UnsupportedRecipeArgumentError,
                    "Non-finite float at #{path} cannot be written to a recipe"
            end
            {"kind" => "float", "value" => object}
          when String
            {"kind" => "string", "value" => object}
          when Symbol
            {"kind" => "symbol", "value" => object.to_s}
          when Array
            {
              "kind" => "array",
              "items" => object.each_with_index.map { |item, index|
                encode_value(item, path: "#{path}[#{index}]")
              }
            }
          when Hash
            {
              "kind" => "map",
              "entries" => object.each_with_index.map { |(key, value), index|
                [
                  encode_value(key, path: "#{path}.keys[#{index}]"),
                  encode_value(value, path: "#{path}[#{key.inspect}]")
                ]
              }
            }
          else
            raise UnsupportedRecipeArgumentError,
                  "Argument at #{path} (#{object.class}) cannot be written to a recipe"
          end
        end

        def raw_value?(object)
          case object
          when nil, true, false, Integer, Float, String, Symbol, Array, Hash
            true
          else
            false
          end
        end

        def next_id
          id = "u#{@counter}"
          @counter += 1
          id
        end
      end
    end
  end
end
