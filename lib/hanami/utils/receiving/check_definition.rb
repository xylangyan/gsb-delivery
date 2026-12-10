# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # One check as written in one recipe version.
      #
      # @since 3.0.2
      class CheckDefinition
        attr_reader :recipe_no, :version, :check_no, :original_no, :name, :position

        # @since 3.0.2
        def initialize(recipe_no:, version:, check_no:, original_no:, name:, position:)
          @recipe_no = recipe_no.to_s
          @version = version
          @check_no = check_no.to_s
          @original_no = original_no.to_s
          @name = name.to_s
          @position = Integer(position)
          freeze
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def same_check?(other)
          name == other.name
        end

        # @return [Hash]
        #
        # @since 3.0.2
        def to_h
          {
            recipe_no: recipe_no,
            version: version,
            check_no: check_no,
            original_no: original_no,
            name: name,
            position: position
          }
        end
      end
    end
  end
end
