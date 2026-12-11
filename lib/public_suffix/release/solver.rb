# frozen_string_literal: true

module PublicSuffix
  module Release

    # A single host/sign-off constraint over the shared rule variables.
    #
    # `order` lists local variable indices in PSL precedence order
    # (highest precedence first). `accept` is the set of variable indices whose
    # solo receipt equals the signed expectation. `default_ok` says the
    # implicit `*` default rule also satisfies the row.
    class Constraint

      attr_reader :ref, :order, :accept, :default_ok, :order_mask, :accept_mask

      def initialize(ref:, order:, accept:, default_ok:)
        @ref = ref
        @order = order.freeze
        @accept = accept.to_set.freeze
        @default_ok = !!default_ok
        @order_mask = @order.reduce(0) { |mask, index| mask | (1 << index) }
        @accept_mask = @accept.reduce(0) { |mask, index| mask | (1 << index) }
      end

      def acceptable?(index)
        @accept.include?(index)
      end

      # Mask of variables ranked higher than `index` in this constraint order.
      def higher_mask(index)
        position = @order.index(index)
        return 0 if position.nil? || position.zero?

        @order[0...position].reduce(0) { |mask, var| mask | (1 << var) }
      end

    end

    # Exact minimum-cost selection for the ordered-priority constraint system.
    #
    # The search branches on the winning option of the tightest open row and
    # propagates the forced include/exclude commitments. Costs are non-negative,
    # so accumulated cost is monotonic and branch-and-bound prunes everything
    # that cannot beat the best feasible book found so far.
    class MinimumCostSolver

      Result = Struct.new(:feasible, :selected_indices, :cost, :nodes, :elapsed, :failure_ref, keyword_init: true)

      def self.solve(variables, constraints)
        new(variables, constraints).call
      end

      def initialize(variables, constraints)
        @variables = variables
        @costs = variables.map { |spec| Release.normalize_cost(spec.cost) }
        @constraints = constraints
        @best_mask = nil
        @best_cost = nil
        @nodes = 0
        @failure_ref = nil
        @started_at = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      end

      def call
        dfs(0, 0, 0)

        elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - @started_at
        if @best_mask.nil?
          Result.new(feasible: false, selected_indices: [], cost: nil,
                     nodes: @nodes, elapsed: elapsed, failure_ref: @failure_ref)
        else
          selected = (0...@variables.size).select { |index| (@best_mask & (1 << index)) != 0 }
          cost = selected.sum { |index| @costs[index] }
          Result.new(feasible: true, selected_indices: selected, cost: cost,
                     nodes: @nodes, elapsed: elapsed, failure_ref: nil)
        end
      end

      private

      def dfs(selected, excluded, cost)
        @nodes += 1
        return if @best_cost && cost > @best_cost

        selected, excluded, cost, contradiction_ref = propagate(selected, excluded, cost)
        if contradiction_ref
          @failure_ref ||= contradiction_ref
          return
        end

        open_constraints = []
        @constraints.each do |constraint|
          status = row_status(constraint, selected, excluded)
          return if status == :contradiction
          open_constraints << constraint if status == :open
        end

        if open_constraints.empty?
          record_solution(selected, cost)
          return
        end

        constraint = choose_branch(open_constraints, selected, excluded)
        options = viable_options(constraint, selected, excluded)
        options.sort_by { |option| option_sort_key(option, selected) }.each do |option|
          next if @best_cost && cost > @best_cost

          next_selected, next_excluded, added_cost = commit(constraint, option, selected, excluded)
          dfs(next_selected, next_excluded, cost + added_cost)
        end
      end

      # Applies unit commitments until a fixed point or a contradiction.
      def propagate(selected, excluded, cost)
        loop do
          changed = false

          @constraints.each do |constraint|
            status = row_status(constraint, selected, excluded)
            next unless status == :open

            options = viable_options(constraint, selected, excluded)
            if options.empty?
              @failure_ref ||= constraint.ref
              return [selected, excluded, cost, constraint.ref]
            end

            next unless options.size == 1

            option = options.first
            selected, excluded, added = commit(constraint, option, selected, excluded)
            cost += added
            changed = true
          end

          break unless changed
        end

        [selected, excluded, cost, nil]
      end

      # Returns :ok (fixed acceptable winner), :contradiction, or :open.
      def row_status(constraint, selected, excluded)
        order = constraint.order

        order.each_with_index do |var, position|
          bit = 1 << var
          if (selected & bit) != 0
            higher = order[0...position]
            higher_decided_off = higher.all? { |higher_var| (excluded & (1 << higher_var)) != 0 }
            return :open unless higher_decided_off

            return constraint.acceptable?(var) ? :ok : :contradiction
          end
        end

        if order.all? { |var| (excluded & (1 << var)) != 0 }
          return constraint.default_ok ? :ok : :contradiction
        end

        :open
      end

      def viable_options(constraint, selected, excluded)
        options = []

        if constraint.default_ok && (selected & constraint.order_mask).zero?
          options << [:default]
        end

        constraint.accept.each do |var|
          bit = 1 << var
          next if (excluded & bit) != 0
          next if (selected & constraint.higher_mask(var)) != 0

          options << [:rule, var]
        end

        options
      end

      def commit(constraint, option, selected, excluded)
        if option[0] == :default
          [selected, excluded | constraint.order_mask, 0]
        else
          var = option[1]
          bit = 1 << var
          added = (selected & bit).zero? ? @costs[var] : 0
          [selected | bit, excluded | constraint.higher_mask(var), added]
        end
      end

      def choose_branch(open_constraints, selected, excluded)
        open_constraints.min_by do |constraint|
          ref_index = constraint.ref.respond_to?(:index) ? constraint.ref.index.to_i : 0
          [viable_options(constraint, selected, excluded).size, ref_index]
        end
      end

      def option_sort_key(option, selected)
        if option[0] == :default
          [0, 0]
        else
          var = option[1]
          incremental = (selected & (1 << var)).zero? ? @costs[var] : 0
          [1, incremental, var]
        end
      end

      def record_solution(mask, cost)
        if @best_mask.nil? || cost < @best_cost
          @best_mask = mask
          @best_cost = cost
        end
      end

    end

  end
end
