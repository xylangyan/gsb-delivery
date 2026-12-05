# frozen_string_literal: true

module Dry
  module Transformer
    Error = Class.new(StandardError)
    FunctionAlreadyRegisteredError = Class.new(Error)

    class FunctionNotFoundError < Error
      def initialize(function, source = nil)
        if source
          super "No registered function #{source}[:#{function}]"
        else
          super "No globally registered function for #{function}"
        end
      end
    end

    class ImplementationAlreadyRegisteredError < Error
    end

    class ImplementationNotFoundError < Error
      attr_reader :identity

      def initialize(identity)
        @identity = identity
        warehouse, name, version = identity
        super "No registered implementation #{warehouse}/#{name} v#{version}"
      end
    end

    # Raised when a recipe cannot be reopened because a usage points at an
    # implementation that is not present in the registry under its exact
    # warehouse/name/version identity.
    class MissingImplementationError < Error
      attr_reader :identity, :path

      def initialize(identity, path)
        @identity = identity
        @path = path
        warehouse, name, version = identity
        super "Cannot reopen usage #{format_path(path)}: " \
              "no registered implementation #{warehouse}/#{name} v#{version}"
      end

      private

      def format_path(path)
        Recipe.format_path(path)
      end
    end

    class UnsupportedRecipeArgumentError < Error
    end

    class UnknownUsageError < Error
    end

    class UnapprovedRevisionError < Error
    end

    class RecipeFormatError < Error
    end
  end
end
