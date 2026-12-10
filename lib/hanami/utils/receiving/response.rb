# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # The service answer for one item, derived from its actual receipt.
      #
      # @since 3.0.2
      class Response
        attr_reader :item_id, :receipt_id, :state, :outcome, :recipe, :acceptance
        attr_reader :checks, :approvals, :retained_recipes, :rejection, :completion
        attr_reader :created_at

        # @since 3.0.2
        def initialize(item_id:, receipt_id:, state:, outcome:, recipe:, acceptance:,
                       checks:, approvals:, retained_recipes:, rejection:, completion:,
                       created_at: Time.now)
          @item_id = item_id.to_s
          @receipt_id = receipt_id.to_s
          @state = state.to_sym
          @outcome = outcome.to_sym
          @recipe = recipe
          @acceptance = acceptance.freeze
          @checks = checks.freeze
          @approvals = approvals.freeze
          @retained_recipes = retained_recipes.freeze
          @rejection = rejection
          @completion = completion
          @created_at = created_at
          freeze
        end

        # @return [String]
        #
        # @since 3.0.2
        def recipe_no
          recipe.recipe_no
        end

        # @return [String, Integer]
        #
        # @since 3.0.2
        def version
          recipe.version
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def closed?
          state == :closed
        end

        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def executed_checks
          checks.select { |record| record[:state] == :completed }
        end

        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def started_checks
          checks.select { |record| record[:state] == :running }
        end

        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def unexecuted_checks
          checks.select { |record| record[:state] == :pending }
        end

        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def stopped_checks
          checks.select { |record| record[:state] == :stopped }
        end

        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def errored_checks
          checks.select { |record| record[:state] == :errored }
        end

        # @return [Array<String>]
        #
        # @since 3.0.2
        def approval_sources
          approvals.map { |approval| approval[:source] }
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def resumable?
          !closed? && started_checks.empty? && stopped_checks.empty? &&
            errored_checks.empty? && executed_checks.any? &&
            checks.any? { |record| record[:awaiting_external] }
        end

        # @return [Hash]
        #
        # @since 3.0.2
        def to_h
          {
            item_id: item_id,
            receipt_id: receipt_id,
            state: state,
            outcome: outcome,
            recipe_no: recipe_no,
            version: version,
            acceptance: acceptance.dup,
            checks: checks.map(&:dup),
            approvals: approvals.map(&:dup),
            approval_sources: approval_sources,
            retained_recipes: retained_recipes.map(&:dup),
            rejection: rejection&.dup,
            completion: completion&.dup,
            resumable: resumable?
          }
        end

        # @return [String]
        #
        # @since 3.0.2
        def inspect
          "#<#{self.class.name} item_id=#{item_id.inspect} receipt_id=#{receipt_id.inspect} " \
            "state=#{state.inspect} outcome=#{outcome.inspect} recipe=#{recipe_no}/#{version}>"
        end
      end
    end
  end
end
