# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # The actual receipt for one physical item.
      #
      # The receipt owns the checks and their execution counts. Completed
      # checks keep the definition they ran under; open tail checks may be
      # rebound to a supervisor-approved recipe. A refused transfer leaves
      # this receipt unchanged and usable under its original basis.
      #
      # @since 3.0.2
      class Receipt
        # @since 3.0.2
        STATES = %i[received paused closed].freeze

        attr_reader :id, :item_id, :recipe, :checks, :state, :approvals
        attr_reader :acceptance, :completion, :rejection, :created_at

        # @since 3.0.2
        def initialize(id:, item_id:, recipe:, checks: nil, state: :received,
                       approvals: [], acceptance: {}, completion: nil, rejection: nil,
                       created_at: Time.now)
          @id = id.to_s
          @item_id = item_id.to_s
          @recipe = recipe
          @checks = normalize_checks(
            checks || recipe.ordered_checks.map { |definition| CheckRecord.new(definition: definition) }
          )
          @state = state.to_sym
          @approvals = approvals.freeze
          @acceptance = acceptance.freeze
          @completion = completion&.freeze
          @rejection = rejection&.freeze
          @created_at = created_at
          validate!
          freeze
        end

        # @return [Hash]
        #
        # @since 3.0.2
        def to_h
          {
            id: id,
            item_id: item_id,
            recipe: {recipe_no: recipe.recipe_no, version: recipe.version},
            state: state,
            outcome: outcome,
            checks: checks.map(&:to_h),
            approvals: approvals.map(&:to_h),
            acceptance: acceptance.dup,
            completion: completion&.dup,
            rejection: rejection&.dup
          }
        end

        # @param name [String]
        #
        # @return [CheckRecord, nil]
        #
        # @since 3.0.2
        def check(name)
          checks.find { |record| record.definition.name == name.to_s }
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def closed?
          state == :closed
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def paused?
          state == :paused
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def has_completed_check?
          checks.any?(&:completed?)
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def has_failure?
          checks.any?(&:failed?)
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def awaiting_external?
          checks.any?(&:awaiting_external?)
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def can_resume?
          return false if closed? || has_failure?
          return false unless started_checks.empty?

          has_completed_check? && awaiting_external?
        end

        # @return [Symbol]
        #
        # @since 3.0.2
        def outcome
          return :errored if checks.any?(&:errored?)
          return :stopped if checks.any?(&:stopped?)
          return :completed if closed?
          return :awaiting_external if awaiting_external?
          return :completed if !checks.empty? && checks.all?(&:completed?)

          :in_progress
        end

        # @return [Array<CheckRecord>]
        #
        # @since 3.0.2
        def executed_checks
          checks.select(&:completed?)
        end

        # @return [Array<CheckRecord>]
        #
        # @since 3.0.2
        def started_checks
          checks.select(&:running?)
        end

        # @return [Array<CheckRecord>]
        #
        # @since 3.0.2
        def unexecuted_checks
          checks.select(&:pending?)
        end

        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def retained_recipes
          executed_checks.group_by do |record|
            [record.definition.recipe_no, record.definition.version]
          end.map do |(recipe_no, version), records|
            {
              recipe_no: recipe_no,
              version: version,
              checks: records.map { |record| record.definition.name }
            }
          end
        end

        # Reasons a transfer to the target recipe would be refused.
        #
        # Completed checks must still exist, under the same original item
        # number, in the same order. A check inserted before a completed check
        # also blocks the transfer.
        #
        # @param target [Recipe]
        #
        # @return [Array<Hash>]
        #
        # @since 3.0.2
        def transfer_gaps(target)
          reasons = []
          completed = executed_checks

          completed.each do |record|
            definition = target.check(record.definition.name)

            if definition.nil?
              reasons << gap(:completed_check_removed, record)
            elsif definition.original_no != record.definition.original_no
              reasons << gap(:completed_check_renumbered, record,
                target_original_no: definition.original_no,
                target_check_no: definition.check_no)
            end
          end

          definitions = completed.filter_map do |record|
            definition = target.check(record.definition.name)
            [record, definition] if definition
          end

          definitions.each_cons(2) do |(_, earlier), (record, later)|
            next unless later.position < earlier.position

            reasons << gap(:completed_check_reordered, record)
          end

          completed.each do |record|
            definition = target.check(record.definition.name)
            next unless definition

            target.ordered_checks.each do |candidate|
              next unless candidate.position < definition.position
              next if completed.any? { |done| done.definition.name == candidate.name }
              next if checks.any? { |existing| existing.definition.name == candidate.name }

              reasons << gap(:inserted_before_completed, record, inserted: candidate.name)
            end
          end

          reasons.uniq
        end

        # Returns a copy recording the refusal, without changing its state or
        # checks. The approval that was refused remains registered and usable.
        #
        # @since 3.0.2
        def with_rejection(reasons, approval_id:, at: Time.now)
          copy(
            rejection: {
              approval_id: approval_id.to_s,
              reasons: reasons.map(&:dup),
              rejected_at: at
            }
          )
        end

        # @since 3.0.2
        def copy(changes = {})
          self.class.new(
            id: id,
            item_id: item_id,
            recipe: recipe,
            checks: checks,
            state: state,
            approvals: approvals,
            acceptance: acceptance,
            completion: completion,
            rejection: rejection,
            created_at: created_at,
            **changes
          )
        end

        private

        def normalize_checks(checks)
          checks.map do |entry|
            entry.is_a?(CheckRecord) ? entry : CheckRecord.new(definition: entry)
          end.freeze
        end

        def gap(code, record, extra = {})
          message = case code
                    when :completed_check_removed
                      "completed check #{record.definition.name} " \
                        "(original item #{record.definition.original_no}) was removed"
                    when :completed_check_renumbered
                      "completed check #{record.definition.name} moved from original item " \
                        "#{record.definition.original_no} to #{extra[:target_original_no]}"
                    when :completed_check_reordered
                      "completed check #{record.definition.name} is out of order"
                    when :inserted_before_completed
                      "check #{extra[:inserted]} was inserted before completed check " \
                        "#{record.definition.name}"
                    else
                      code.to_s
                    end

          {
            code: code,
            check: record.definition.name,
            original_no: record.definition.original_no,
            message: message
          }.merge(extra)
        end

        def validate!
          raise InvalidTransition, "unknown receipt state: #{state}" unless STATES.include?(state)
          raise RecipeConflict, "receipt needs a recipe" unless recipe.is_a?(Recipe)
          raise InvalidTransition, "paused receipt must await paper" if paused? && !awaiting_external?
        end
      end
    end
  end
end
