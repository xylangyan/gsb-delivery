# frozen_string_literal: true

module Zip
  module Package
    # Builds the "cannot deliver" explanation:
    #
    # * a minimal set of lookup requirements whose removal makes the catalog
    #   deliverable (removing any one of them from the set leaves a package),
    # * the actual records competing for each of those requirements, and
    # * for every blocked card, each approved alternative and the actual
    #   record that would preempt it.
    class ConflictAnalysis
      def initialize(catalog, order = [])
        @catalog = catalog
        @order = order
      end

      def report
        subset = minimal_conflicting_subset
        ConflictReport.new(
          message: message_for(subset),
          requirements: subset,
          conflicts: subset.map { |lookup| conflict_for(lookup, subset) },
          alternatives: blocked_alternatives(subset)
        )
      end

      private

      def minimal_conflicting_subset
        current = @catalog.lookups.dup
        @catalog.lookups.each do |requirement|
          trial = current.reject { |candidate| candidate.equal?(requirement) }
          current = trial unless feasible?(trial)
        end
        current
      end

      def feasible?(lookups)
        catalog = Catalog.new(@catalog.cards.values, lookups: lookups)
        Selector.new(catalog, order: @order).feasible?
      end

      def message_for(subset)
        if subset.empty?
          return 'No selection satisfies the fixed delivery order and hand-off order constraints'
        end

        names = subset.map { |lookup| "#{lookup.machine}:#{lookup.name}" }
        "Cannot deliver a package: conflicting lookup requirements #{names.join(', ')}"
      end

      def conflict_for(requirement, subset)
        Conflict.new(requirement, competing_records(requirement, subset))
      end

      # Records that share the requirement's name slot. With the requirement
      # in force, one of these wins; the requirement's own card is not a
      # competitor.
      def competing_records(requirement, subset)
        target_card = @catalog.card(requirement.card_key)
        matches = []
        @catalog.each_card do |card|
          next if card.key == target_card.key
          next unless subset.any? { |lookup| lookup.card_key == card.key }

          card.options.each do |option|
            if requirement.a?
              matches << option if option.matches_a?(requirement.name) || requirement.self_name?
            elsif option.b_path_utf8 == requirement.name || requirement.self_name?
              matches << option
            end
          end
        end
        matches.uniq
      end

      # Every approved alternative for a card that takes part in the minimal
      # conflict, and the actual record that preempts it on each machine.
      def blocked_alternatives(subset)
        card_keys = subset.map(&:card_key).uniq
        result = []
        @catalog.each_card do |card|
          next if card.options.size < 2
          next unless card_keys.include?(card.key)

          card.options.each do |option|
            blockers = blocking_requirements(card, option, subset)
            next if blockers.empty?

            preemptions = blockers.filter_map do |requirement, record|
              Preemption.new(requirement.machine, requirement, record) if record
            end
            result << BlockedAlternative.new(card, option, preemptions)
          end
        end
        result
      end

      # A requirement is a blocker for an alternative when forcing the
      # alternative and relaxing that one requirement yields a deliverable
      # package. Each returned record is the lookup winner obtained under
      # those conditions.
      def blocking_requirements(card, option, _subset)
        blockers = []
        @catalog.lookups.each do |requirement|
          relaxed = @catalog.lookups.reject { |candidate| candidate.equal?(requirement) }
          replacement = Card.new(key: card.key, content: card.content, options: [option])
          cards = @catalog.cards.values.map do |candidate|
            candidate.key == card.key ? replacement : candidate
          end
          catalog = Catalog.new(cards, lookups: relaxed)
          selection = Selector.new(catalog, order: @order).find_selection
          next unless selection

          record = winner_for(selection, requirement)
          blockers << [requirement, record] if record
        end
        blockers
      end

      # With the blocker relaxed, ask the same A/B rules who wins the blocked
      # requirement's name.
      def winner_for(selection, requirement)
        by_key = selection.by_key
        target = by_key[requirement.card_key]
        return nil unless target

        if requirement.a?
          wanted = requirement.self_name? ? target.fold : Package.unicode_fold(requirement.name)
          winner = selection.assignments
                             .select { |assignment| assignment.fold == wanted }
                             .min_by(&:local_index)
        else
          wanted = requirement.self_name? ? target.b_path : requirement.name
          winner = selection.central
                             .select { |assignment| assignment.b_path == wanted }
                             .last
        end
        return nil unless winner

        {
          card_key: winner.key,
          primary_name: winner.primary_name,
          b_path: winner.b_path
        }
      end

    end
  end
end
