# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # Execution of one check on one receipt.
      #
      # `entries` is the number of times the check was actually entered.
      # `completions` is the number of times it actually completed. A check
      # that was never entered has both counts as `nil`.
      #
      # @since 3.0.2
      class CheckRecord
        # @since 3.0.2
        STATES = %i[pending running completed stopped errored].freeze

        attr_reader :definition, :state, :entries, :completions, :reason, :attempts
        attr_reader :awaiting_external

        # @since 3.0.2
        def initialize(definition:, state: :pending, entries: nil, completions: nil,
                       reason: nil, awaiting_external: false, attempts: 0)
          @definition = definition
          @state = state.to_sym
          @entries = entries
          @completions = completions
          @reason = reason
          @awaiting_external = awaiting_external == true
          @attempts = Integer(attempts)
          validate!
          freeze
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def pending?
          state == :pending
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def running?
          state == :running
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def completed?
          state == :completed
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def stopped?
          state == :stopped
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def errored?
          state == :errored
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def failed?
          stopped? || errored?
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def awaiting_external?
          awaiting_external
        end

        # @return [Boolean]
        #
        # @since 3.0.2
        def executed?
          entries && entries.positive?
        end

        # @return [CheckRecord]
        #
        # @since 3.0.2
        def start
          if completed? && awaiting_external?
            raise InvalidTransition, "check #{definition.name} is already complete"
          end

          return self if running?
          raise InvalidTransition, "check #{definition.name} ended without completing" if failed?

          self.class.new(
            definition: definition,
            state: :running,
            entries: (entries || 0) + 1,
            completions: completions,
            attempts: attempts + (completed? ? 1 : 0),
            reason: nil
          )
        end

        # @return [CheckRecord]
        #
        # @since 3.0.2
        def finish(awaiting_external: false)
          if completed?
            if awaiting_external && !awaiting_external?
              raise InvalidTransition, "a completed check cannot change its paper status"
            end

            return self
          end

          raise InvalidTransition, "check #{definition.name} ended without completing" if failed?

          self.class.new(
            definition: definition,
            state: :completed,
            entries: (entries || 0) + (running? ? 0 : 1),
            completions: (completions || 0) + 1,
            awaiting_external: awaiting_external,
            attempts: attempts + (running? ? 0 : 1)
          )
        end

        # @return [CheckRecord]
        #
        # @since 3.0.2
        def stop(reason:)
          return self if stopped?
          raise InvalidTransition, "completed check #{definition.name} cannot be stopped" if completed?

          self.class.new(
            definition: definition,
            state: :stopped,
            entries: entries || 1,
            completions: completions || 0,
            reason: reason
          )
        end

        # @return [CheckRecord]
        #
        # @since 3.0.2
        def fail(reason:)
          return self if errored?
          raise InvalidTransition, "completed check #{definition.name} cannot error" if completed?

          self.class.new(
            definition: definition,
            state: :errored,
            entries: entries || 1,
            completions: completions || 0,
            reason: reason
          )
        end

        # @param definition [CheckDefinition]
        #
        # @return [CheckRecord]
        #
        # @since 3.0.2
        def rebind(definition)
          self.class.new(
            definition: definition,
            state: state,
            entries: entries,
            completions: completions,
            reason: reason,
            awaiting_external: awaiting_external,
            attempts: attempts
          )
        end

        # @return [Hash]
        #
        # @since 3.0.2
        def to_h
          {
            check_no: definition.check_no,
            original_no: definition.original_no,
            name: definition.name,
            recipe_no: definition.recipe_no,
            version: definition.version,
            state: state,
            entries: entries,
            completions: completions,
            reason: reason,
            awaiting_external: awaiting_external?
          }
        end

        private

        def validate!
          raise InvalidTransition, "unknown check state: #{state}" unless STATES.include?(state)

          if pending?
            raise InvalidTransition, "pending check cannot carry counts" if entries || completions
            raise InvalidTransition, "pending check cannot wait for paper" if awaiting_external
          else
            raise InvalidTransition, "entered check needs an entry count" if entries.nil?
            raise InvalidTransition, "entry count cannot be negative" if entries.negative?

            if running?
              if completions && completions.negative?
                raise InvalidTransition, "completion count cannot be negative"
              end
            else
              raise InvalidTransition, "finished check needs a completion count" if completions.nil?
              raise InvalidTransition, "completion count cannot be negative" if completions.negative?
            end
          end

          if awaiting_external && !completed?
            raise InvalidTransition, "only a completed check can wait for paper"
          end
        end
      end
    end
  end
end
