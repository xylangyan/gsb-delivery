# frozen_string_literal: true

module PublicSuffix
  module Release

    # The result of a minimum-cost release plan.
    class Plan

      attr_reader :rules, :rows, :selected, :total_cost, :feasible, :stuck,
                  :components, :elapsed, :solver_nodes, :compare_suffix, :generated_at

      def initialize(rules:, rows:, selected:, total_cost:, feasible:, stuck:,
                    components:, elapsed:, solver_nodes:, compare_suffix:)
        @rules = rules
        @rows = rows
        @selected = selected
        @total_cost = total_cost
        @feasible = feasible
        @stuck = stuck
        @components = components
        @elapsed = elapsed
        @solver_nodes = solver_nodes
        @compare_suffix = compare_suffix
        @generated_at = Time.now.utc
      end

      def selected_ids
        @selected.map(&:id)
      end

      def approved_rules
        @rules.select(&:approved?)
      end

      def to_h
        {
          "status" => @feasible ? "planned" : "infeasible",
          "feasible" => @feasible,
          "total_cost" => @total_cost,
          "minimum_cost" => @feasible ? @total_cost : nil,
          "selected_rule_ids" => selected_ids,
          "selected_rules" => @selected.map(&:to_h),
          "rule_count" => @rules.size,
          "approved_rule_count" => approved_rules.size,
          "selected_count" => @selected.size,
          "signoff_row_count" => @rows.size,
          "component_count" => @components,
          "solver_nodes" => @solver_nodes,
          "elapsed_seconds" => @elapsed.round(6),
          "compare_suffix" => @compare_suffix,
          "stuck_hosts" => @stuck.map(&:to_h),
          "generated_at" => @generated_at.iso8601
        }
      end

    end

    # Builds the joint optimization problem from approved source rules and the
    # business sign-off, solves it exactly, and localizes blocking hosts.
    class Planner

      def initialize(rules:, signoff:, compare_suffix: true)
        @rules = Array(rules).map { |rule| RuleSpec.coerce(rule) }
        @rows = SignOffRow.expand_all(signoff)
        @compare_suffix = compare_suffix
        @started_at = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      end

      def call
        approved = @rules.select(&:approved?)
        indexes = {
          PUBLIC  => RuleIndex.new(approved.select(&:public?)),
          PRIVATE => RuleIndex.new(approved)
        }
        specs_by_id = approved.each_with_object({}) { |spec, hash| hash[spec.id] = spec }

        row_data = @rows.map { |row| build_row_constraint(row, indexes[row.caliber], specs_by_id) }

        impossible = row_data.reject(&:satisfiable_in_pool?)
        stuck = impossible.map { |data| stuck_from_row(data, reason: "no approved rule in this caliber produces the signed result") }

        decision_ids = row_data.flat_map(&:acceptable_ids).uniq
        components = decompose_components(row_data, decision_ids)
        selected = []
        total_cost = 0
        solver_nodes = 0
        feasible = stuck.empty?

        if feasible
          components.each do |component|
            result = solve_component(component, row_data, specs_by_id, decision_ids)
            solver_nodes += result[:nodes]
            unless result[:feasible]
              feasible = false
              stuck.concat(component_stuck(component, row_data, result))
              break
            end

            result[:selected].each { |spec| selected << spec }
            total_cost += result[:cost]
          end
        end

        selected.sort_by! { |spec| [spec.section.to_s, spec.key, spec.id] }
        elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - @started_at

        Plan.new(
          rules: @rules, rows: @rows, selected: selected, total_cost: total_cost,
          feasible: feasible, stuck: stuck, components: components.size,
          elapsed: elapsed, solver_nodes: solver_nodes, compare_suffix: @compare_suffix
        )
      end

      private

      # Per-row matching + acceptable-winner analysis against the whole approved pool.
      def build_row_constraint(row, index, specs_by_id)
        # Malformed inputs (leading dot, scheme, blank) are deterministic
        # rejection rows produced by normalization, independent of rule choice;
        # they are reconciled by the reader gate but never constrain selection.
        if row.invalid_input? || row.host.nil? || row.host.empty?
          return RowData.new(row, [], [], true, nil, [])
        end

        matches = index.matches(row.host)
        ordered = Precedence.order(matches)

        acceptable = []
        outcomes = {}
        ordered.each do |spec|
          result = ReceiptCalculator.for_spec(row.host, spec)
          receipt_like = Receipt.new(
            raw_host: row.raw_host, host: row.host, caliber: row.caliber,
            suffix: result[:suffix], domain: result[:domain],
            registrable: result[:registrable], status: result[:status],
            rule_text: spec.rule_text, rule_kind: spec.kind, rule_id: spec.id,
            source: spec.source
          )
          outcomes[spec.id] = receipt_like
          acceptable << spec.id if row.matches_receipt?(receipt_like, compare_suffix: @compare_suffix)
        end

        default_result = ReceiptCalculator.default_result(row.host)
        default_receipt = Receipt.new(
          raw_host: row.raw_host, host: row.host, caliber: row.caliber,
          suffix: default_result[:suffix], domain: default_result[:domain],
          registrable: default_result[:registrable], status: default_result[:status],
          rule_text: "*", rule_kind: :wildcard
        )
        default_ok = row.matches_receipt?(default_receipt, compare_suffix: @compare_suffix)

        RowData.new(row, ordered.map(&:id), acceptable, default_ok, outcomes, ordered)
      end

      # Connect rows through every decision variable that appears in their
      # precedence match list (including rules that block a row while being a
      # witness for another row), then solve each component independently.
      def decompose_components(row_data, decision_ids)
        decision_set = decision_ids.to_set
        parent = {}
        find_root = lambda do |id|
          parent[id] ||= id
          parent[id] == id ? id : (parent[id] = find_root.call(parent[id]))
        end
        union = lambda do |a, b|
          ra = find_root.call(a)
          rb = find_root.call(b)
          parent[rb] = ra unless ra == rb
        end

        row_data.each do |data|
          vars = data.coupling_ids(decision_set)
          vars.each { |id| find_root.call(id) }
          vars.each_cons(2) { |a, b| union.call(a, b) } if vars.size > 1
        end

        groups = Hash.new { |hash, key| hash[key] = [] }
        row_data.each_with_index do |data, index|
          vars = data.coupling_ids(decision_set)
          root = vars.empty? ? :"row-#{index}" : find_root.call(vars.first)
          groups[root] << index
        end

        groups.values
      end

      def solve_component(row_indices, row_data, specs_by_id, decision_ids)
        component_rows = row_indices.map { |index| row_data[index] }
        decision_set = decision_ids.to_set
        var_ids = component_rows.flat_map { |data| data.coupling_ids(decision_set) }.uniq.sort
        local_index = var_ids.each_with_index.to_h

        variables = var_ids.map { |id| specs_by_id.fetch(id) }
        constraints = component_rows.map do |data|
          order = data.order_ids.select { |id| local_index.key?(id) }.map { |id| local_index[id] }
          accept = data.acceptable_ids.select { |id| local_index.key?(id) }.map { |id| local_index[id] }
          Constraint.new(ref: data.row, order: order, accept: accept, default_ok: data.default_ok)
        end

        result = MinimumCostSolver.solve(variables, constraints)
        if result.feasible
          selected = result.selected_indices.map { |local| variables[local] }
          { feasible: true, selected: selected, cost: result.cost, nodes: result.nodes }
        else
          { feasible: false, selected: [], cost: nil, nodes: result.nodes,
            failure_ref: result.failure_ref, component_rows: component_rows }
        end
      end

      def stuck_from_row(data, reason:)
        row = data.row
        related = data.ordered_specs.map { |spec| spec.to_h.merge("outcome" => data.outcome_for(spec.id)&.to_h) }
        actual = data.default_ok ? default_actual_h(data) : related.first&.dig("outcome")
        StuckHost.new(
          host: row.host, raw_host: row.raw_host, caliber: row.caliber,
          reason: reason, expected: row.expected_h, actual: actual,
          related_rules: related, row_index: row.index
        )
      end

      def component_stuck(component_indices, row_data, result)
        rows = result[:component_rows] || component_indices.map { |index| row_data[index] }
        failure_row = result[:failure_ref]
        target = rows.find { |data| data.row == failure_row } || rows.max_by { |data| data.order_ids.size }
        [stuck_from_row(target, reason: "joint selection cannot satisfy all sign-off rows without a prefix/suffix conflict")]
      end

      def default_actual_h(data)
        ReceiptCalculator.default_result(data.row.host).transform_keys(&:to_s)
      end

      # Internal per-row analysis bundle.
      class RowData

        attr_reader :row, :order_ids, :acceptable_ids, :default_ok, :outcomes, :ordered_specs

        def initialize(row, order_ids, acceptable_ids, default_ok, outcomes, ordered_specs)
          @row = row
          @order_ids = order_ids
          @acceptable_ids = acceptable_ids
          @default_ok = default_ok
          @outcomes = outcomes || {}
          @ordered_specs = ordered_specs || []
        end

        def coupling_ids(decision_set)
          @order_ids.select { |id| decision_set.include?(id) }.uniq
        end

        def satisfiable_in_pool?
          !@acceptable_ids.empty? || @default_ok
        end

        def outcome_for(spec_id)
          @outcomes[spec_id]
        end

      end

    end

  end
end
