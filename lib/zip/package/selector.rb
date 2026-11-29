# frozen_string_literal: true

module Zip
  module Package
    # Chooses one approved name option per claim card and a central-directory
    # order. The objective is the lowest total rename cost among selections
    # that satisfy every lookup requirement and every hand-off order
    # constraint.
    #
    # Local (delivery) order is always the order in which cards were
    # submitted. A sees exactly that order. B's last-match rule is applied to
    # the central-directory order, which this class derives from the hand-off
    # constraints plus the B winner edges.
    class Selector
      def initialize(catalog, order: [])
        @catalog = catalog
        @order = normalize_order(order)
        @cards = catalog.cards.values
        @index_by_key = @cards.each_with_index.to_h { |card, index| [card.key, index] }
        @lookups = catalog.lookups
        @a_lookups = @lookups.select(&:a?)
        @b_lookups = @lookups.select(&:b?)
      end

      def solve!
        @solved ||= begin
          validate!
          result = find_selection
          raise InfeasibleError, ConflictAnalysis.new(@catalog, @order).report unless result

          result
        end
      end

      # Returns a Selection, or nil when infeasible. Unlike #solve! this does
      # not build the (potentially recursive) conflict report.
      def find_selection
        validate!
        search!
      end

      def feasible?
        !find_selection.nil?
      end

      private

      def normalize_order(order)
        order.map do |constraint|
          constraint.kind_of?(OrderConstraint) ? constraint : OrderConstraint.new(**constraint)
        end
      end

      def validate!
        @order.each do |constraint|
          [constraint.before, constraint.after].each do |key|
            next if @index_by_key.key?(key)

            raise InvalidOrderError, "Order constraint refers to unknown card #{key.inspect}"
          end
        end

        missing = @cards.select { |card| card.options.empty? }.map(&:key)
        return if missing.empty?

        raise InfeasibleError, ConflictReport.new(
          message: "No approved names for claim card(s) #{missing.inspect}",
          requirements: @lookups,
          conflicts: []
        )
      end

      def search!
        options = @cards.map do |card|
          card.options.each_with_index.map { |option, index| [option, index] }
              .sort_by { |option, index| [option.cost, index] }
        end
        suffix = Array.new(@cards.size + 1, 0)
        (@cards.size - 1).downto(0) do |index|
          suffix[index] = suffix[index + 1] + options[index].map { |option, _| option.cost }.min
        end

        state = { chosen: [], cost: 0, fold_counts: Hash.new(0) }
        @best = nil
        @best_cost = nil
        @best_rank = nil
        dfs(0, options, suffix, state)
        @best
      end

      def dfs(index, options, suffix, state)
        if index == @cards.size
          consider(state)
          return
        end
        return if @best_cost && state[:cost] + suffix[index] >= @best_cost

        options[index].each do |option, _order|
          next unless local_compatible?(index, option, state)

          apply(index, option, state)
          dfs(index + 1, options, suffix, state)
          undo(index, option, state)
        end
      end

      def local_compatible?(index, option, state)
        taken = state[:fold_counts]
        @a_lookups.each do |lookup|
          if lookup.self_name?
            next unless lookup.card_key == @cards[index].key

            # This card's own lookup must be the first local match, so no
            # earlier local record may share the folded name.
            return false if taken[option.fold].positive?
          else
            next unless option.fold == Package.unicode_fold(lookup.name)

            target = @index_by_key[lookup.card_key]
            return false if target.nil? || target > index
          end
        end
        true
      end

      def apply(index, option, state)
        state[:chosen] << [@cards[index], option, index]
        state[:cost] += option.cost
        state[:fold_counts][option.fold] += 1
      end

      def undo(index, option, state)
        state[:fold_counts][option.fold] -= 1
        state[:cost] -= option.cost
        state[:chosen].pop
      end

      def consider(state)
        if @best_cost && state[:cost] > @best_cost
          return
        end

        assignments = state[:chosen].map do |card, option, index|
          Assignment.new(card, option, index)
        end
        graph = build_graph(assignments)
        central = best_central_order(assignments, graph, state)
        return unless central
        return unless a_lookups_met?(assignments)
        return unless b_lookups_met?(assignments, central)

        rank = [state[:cost], variant_rank(assignments, central)]
        if @best_rank && (rank <=> @best_rank) >= 0
          return
        end

        @best = Selection.new(assignments, central)
        @best_cost = state[:cost]
        @best_rank = rank
      end

      # Rank central orders that keep the original option order (and hence the
      # submitted local order) as early as possible. This makes "unchanged"
      # win ties over "reordered".
      def best_central_order(assignments, graph, _state)
        CentralOrder.order(assignments, graph, priority: local_priority(assignments))
      end

      def variant_rank(assignments, central)
        original = assignments.map { |assignment| assignment.option.object_id }
        central.map { |assignment| original.index(assignment.option.object_id) }
      end

      def local_priority(assignments)
        assignments.each_with_index.to_h { |assignment, index| [assignment.key, index] }
      end

      def build_graph(assignments)
        by_key = assignments.to_h { |assignment| [assignment.key, assignment] }
        edges = []

        @order.each { |constraint| edges << [constraint.before, constraint.after] }

        @b_lookups.each do |lookup|
          target = by_key[lookup.card_key]
          next unless target

          assignments.each do |assignment|
            next if assignment.key == target.key

            wanted = lookup.self_name? ? target.b_path : lookup.name
            next unless assignment.b_path == wanted

            edges << [assignment.key, target.key]
          end
        end

        edges
      end

      def a_lookups_met?(assignments)
        @a_lookups.all? do |lookup|
          target = assignments.find { |assignment| assignment.key == lookup.card_key }
          next false unless target

          wanted = lookup.self_name? ? target.fold : Package.unicode_fold(lookup.name)
          next false unless target.fold == wanted

          first = assignments.select { |assignment| assignment.fold == wanted }
                             .min_by(&:local_index)
          first && first.key == target.key
        end
      end

      def b_lookups_met?(assignments, central)
        @b_lookups.all? do |lookup|
          target = central.find { |assignment| assignment.key == lookup.card_key }
          next false unless target

          wanted = lookup.self_name? ? target.b_path : lookup.name
          next false unless target.b_path == wanted

          last = central.select { |assignment| assignment.b_path == wanted }.last
          last && last.key == target.key
        end
      end
    end
  end
end
