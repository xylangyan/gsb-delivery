# frozen_string_literal: true

module Zip
  module Package
    # One lookup requirement and the actual records that compete for its name
    # on the relevant machine.
    class Conflict
      attr_reader :requirement, :winners

      def initialize(requirement, winners)
        @requirement = requirement
        @winners = winners.freeze
        freeze
      end

      def machine
        @requirement.machine
      end

      def name
        @requirement.name
      end

      def card_key
        @requirement.card_key
      end

      def winner_keys
        @winners.map { |winner| winner.respond_to?(:key) ? winner.key : winner }
      end

      def to_h
        {
          requirement: @requirement.to_h,
          winners: @winners.map { |winner| Conflict.describe(winner) }
        }
      end

      def inspect
        "#<#{self.class.name} #{machine}:#{name.inspect} => #{winner_keys.inspect}>"
      end

      def self.describe(winner)
        if winner.kind_of?(Assignment)
          {
            card_key: winner.key,
            primary_name: winner.primary_name,
            b_path: winner.b_path
          }
        elsif winner.kind_of?(NameOption)
          winner.to_h
        else
          winner
        end
      end
    end

    # One approved name option for a blocked card, and the actual records
    # that would take its place on each receiving machine.
    class BlockedAlternative
      attr_reader :card, :option, :preemptions

      def initialize(card, option, preemptions)
        @card = card
        @option = option
        @preemptions = preemptions.freeze
        freeze
      end

      def to_h
        {
          card_key: @card.key,
          primary_name: @option.primary_name,
          b_path: @option.b_path_utf8,
          cost: @option.cost,
          preempted_by: @preemptions.map(&:to_h)
        }
      end

      def inspect
        "#<#{self.class.name} #{@card.key.inspect} #{@option.primary_name.inspect}>"
      end
    end

    # A single actual record that would win a name slot instead of the
    # blocked alternative.
    class Preemption
      attr_reader :machine, :requirement, :record

      def initialize(machine, requirement, record)
        @machine = machine
        @requirement = requirement
        @record = record
        freeze
      end

      def to_h
        {
          machine: @machine,
          requirement: @requirement.to_h,
          by: @record
        }
      end

      def inspect
        "#<#{self.class.name} #{@machine} #{@record.inspect}>"
      end
    end

    # The complete explanation for an infeasible catalog.
    class ConflictReport
      attr_reader :message, :requirements, :conflicts, :alternatives

      def initialize(message:, requirements:, conflicts: [], alternatives: [])
        @message = message
        @requirements = requirements.freeze
        @conflicts = conflicts.freeze
        @alternatives = alternatives.freeze
        freeze
      end

      def to_h
        {
          message: @message,
          requirements: @requirements.map(&:to_h),
          conflicts: @conflicts.map(&:to_h),
          alternatives: @alternatives.map(&:to_h)
        }
      end

      def inspect
        "#<#{self.class.name} #{@message.inspect}>"
      end
    end
  end
end
