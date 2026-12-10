# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # A registered recipe version.
      #
      # Checks are deduplicated by name because a combined inspection runs a
      # same-named check only once. Each definition retains its own recipe
      # version, check number, and original item number.
      #
      # @since 3.0.2
      class Recipe
        attr_reader :recipe_no, :version, :checks, :status

        # @since 3.0.2
        def initialize(recipe_no:, version:, checks:, status: :active)
          @recipe_no = recipe_no.to_s
          @version = version
          @checks = normalize(checks)
          @status = status.to_sym
          freeze
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def active?
          status == :active
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def withdrawn?
          status == :withdrawn
        end

        # @return [Recipe]
        #
        # @since 3.0.2
        def withdraw
          self.class.new(recipe_no: recipe_no, version: version, checks: checks, status: :withdrawn)
        end

        # @param name [String]
        #
        # @return [CheckDefinition, nil]
        #
        # @since 3.0.2
        def check(name)
          checks.find { |definition| definition.name == name.to_s }
        end

        # @return [Array<CheckDefinition>]
        #
        # @since 3.0.2
        def ordered_checks
          checks
        end

        # @return [String]
        #
        # @since 3.0.2
        def id
          "#{recipe_no}/#{version}"
        end

        # @return [Hash]
        #
        # @since 3.0.2
        def to_h
          {
            recipe_no: recipe_no,
            version: version,
            status: status,
            checks: checks.map(&:to_h)
          }
        end

        private

        def normalize(checks)
          definitions = checks.map.with_index do |entry, index|
            next entry if entry.is_a?(CheckDefinition)

            attributes = entry.transform_keys(&:to_sym)
            CheckDefinition.new(
              recipe_no: recipe_no,
              version: version,
              check_no: attributes.fetch(:check_no),
              original_no: attributes.fetch(:original_no),
              name: attributes.fetch(:name),
              position: attributes.fetch(:position) { index }
            )
          end

          definitions.each do |definition|
            unless definition.recipe_no == recipe_no && definition.version == version
              raise RecipeConflict, "check #{definition.check_no} belongs to another recipe"
            end
          end

          definitions.sort_by(&:position).uniq(&:name).freeze
        end
      end
    end
  end
end
