module PgSync
  module Handover
    # Finds the minimum-cost sequence of committable transactions.
    #
    # Cost is the number of distinct business cells (table, key, column) that
    # are ever written as NULL in place of their source value.
    #
    # Independent connected components (rows linked only through objects that
    # already exist in the destination) are planned separately, which keeps the
    # search linear in the number of deliveries instead of their cross-product.
    class Planner
      # model is a Handover::Model
      def initialize(model, row_limit:, check_callback: nil, node_cap: 50_000)
        @model = model
        @row_limit = row_limit
        @check_callback = check_callback
        @node_cap = node_cap
      end

      # Returns a Plan. Raises InfeasiblePlanError when no sequence of
      # transactions can load every row at the given limit.
      def plan
        components = connected_components
        return SingleSearch.new(@model, row_limit: @row_limit, check_callback: @check_callback, node_cap: @node_cap).plan if components.size == 1

        plans = components.map do |row_ids|
          SingleSearch.new(sub_model(row_ids), row_limit: @row_limit, check_callback: @check_callback, node_cap: @node_cap).plan
        end
        merge_plans(plans)
      end

      # Weakly connected components over internal (selected-row) edges. Rows
      # linked only through external destination objects stay independent.
      def connected_components
        adjacency = Hash.new { |h, k| h[k] = [] }
        @model.rows.each do |row|
          row.edges.each do |edge|
            next if edge.external || edge.target_row_id.nil?
            adjacency[row.id] << edge.target_row_id
            adjacency[edge.target_row_id] << row.id
          end
        end

        seen = Set.new
        @model.rows.map(&:id).sort.each_with_object([]) do |start, components|
          next if seen.include?(start)
          group = []
          stack = [start]
          until stack.empty?
            id = stack.pop
            next if seen.include?(id)
            seen << id
            group << id
            stack.concat(adjacency[id])
          end
          components << group
        end
      end

      def sub_model(row_ids)
        keep = row_ids.to_set
        rows = @model.rows.select { |row| keep.include?(row.id) }
        tables = rows.map(&:table).uniq
        slice = lambda do |hash|
          hash.select { |table, _| tables.include?(table) }
        end
        Model.new(
          rows: rows,
          not_null: slice.call(@model.not_null),
          hard_groups: slice.call(@model.hard_groups),
          max_null_checks: slice.call(@model.max_null_checks),
          primary_keys: slice.call(@model.primary_keys)
        )
      end

      # Packs independently planned component transactions into global
      # transactions that respect the row limit while preserving each
      # component's transaction boundaries and order. Cost is additive because
      # components share no rows (and no foreign keys), so a global transaction
      # is committable whenever every component prefix inside it is.
      def merge_plans(plans)
        queues = plans.map(&:transactions).map(&:dup)
        transactions = []
        boundary = start_rows

        until queues.all?(&:empty?)
          capacity = @row_limit
          ops = []
          progressed = false

          queues.each do |queue|
            next if queue.empty?
            next unless queue.first.row_count <= capacity

            tx = queue.shift
            ops.concat(tx.ops)
            capacity -= tx.row_count
            progressed = true
            apply_ops(boundary, tx.ops)
          end

          raise InfeasiblePlanError.new("No feasible handover within #{@row_limit} row operations per transaction", rows: [], reasons: []) unless progressed

          transactions << TxPlan.new(index: transactions.size, ops: ops, stashed_after: stashed_cells(boundary))
        end

        Plan.new(transactions: transactions, cost: plans.sum(&:cost), row_limit: @row_limit)
      end

      def apply_ops(boundary, ops)
        ops.each do |op|
          case op.kind
          when :insert
            boundary[op.row_id] = op.stash_columns
          when :update
            boundary[op.row_id] = []
          end
        end
      end

      private

      def start_rows
        @model.rows.each_with_object({}) { |row, memo| memo[row.id] = :absent }
      end

      def stashed_cells(rows)
        cells = []
        @model.rows.each do |row|
          stash = rows[row.id]
          next unless stash.is_a?(Array)
          stash.each do |column|
            next if row.values[column].nil?
            cells << CellRef.new(row.table, row.key, column)
          end
        end
        cells
      end
    end

    # Minimum-cost search for one connected component using Dijkstra over
    # transaction-boundary states with Pareto dominance pruning.
    class SingleSearch
      def initialize(model, row_limit:, check_callback:, node_cap:)
        @model = model
        @row_limit = row_limit
        @check_callback = check_callback
        @node_cap = node_cap
      end

      def plan
        start = start_rows
        heap = [[0, 0, 0, start]]
        best = {start => 0}
        ever_at = {start => []}
        came_from = {}
        explored = 0
        reachable = [start]

        until heap.empty?
          cost, ops_total, _, state = heap.shift
          next if best[state] && cost > best[state]

          if goal?(state)
            return build_plan(state, came_from, cost)
          end

          explored += 1
          if explored > @node_cap
            raise InfeasiblePlanError.new("Handover search exceeded #{@node_cap} states", rows: [], reasons: [])
          end

          each_transaction(state) do |tx_ops, new_rows, added_cells|
            new_ever = (ever_at[state] + added_cells.map(&:to_s)).uniq.sort
            next_cost = new_ever.size
            next_ops = ops_total + tx_ops.size

            next if dominated?(new_rows, next_cost, best)

            obsolete = best.keys.select { |existing| dominates?(new_rows, next_cost, existing, best[existing]) }
            obsolete.each do |existing|
              best.delete(existing)
              heap.reject! { |_, _, _, s| s == existing }
            end

            known = best[new_rows]
            next if known && known <= next_cost

            best[new_rows] = next_cost
            ever_at[new_rows] = new_ever
            came_from[new_rows] = [state, tx_ops]
            reachable << new_rows
            heap << [next_cost, next_ops, rand, new_rows]
            heap.sort_by! { |c, o, _, _| [c, o] }
          end
        end

        diagnose(reachable)
      end

      private

      # State X dominates Y when X is present everywhere Y is, holds no more
      # stashed columns on those rows, and never paid a higher cost. Anything
      # Y can still finish, X can finish at no greater cost.
      def dominates?(x_rows, x_cost, y_rows, y_cost)
        return false if x_cost > y_cost

        y_rows.all? do |row_id, stash|
          next true if stash == :absent
          x_stash = x_rows[row_id]
          return false if x_stash == :absent
          (x_stash - stash).empty?
        end
      end

      def dominated?(rows, cost, best)
        best.any? { |existing, existing_cost| dominates?(existing, existing_cost, rows, cost) }
      end

      def start_rows
        @model.rows.each_with_object({}) { |row, memo| memo[row.id] = :absent }
      end

      def goal?(rows)
        rows.all? { |_, stash| stash.is_a?(Array) && stash.empty? }
      end

      # Enumerates every committable transaction reachable from +state+ whose
      # row count stays within the receiver limit.
      def each_transaction(state)
        seen = {}
        walked = {}
        available = present_rows(state)

        walk = lambda do |ops, inserted, stashes|
          return if ops.size >= @row_limit

          signature = [stashes, inserted.sort]
          return if walked.key?(signature)
          walked[signature] = true

          candidates(inserted, stashes, available).each do |op|
            next_ops = ops + [op]
            next_inserted = inserted
            next_stashes = stashes.dup

            case op.kind
            when :insert
              next_inserted = inserted + [op.row_id]
              next_stashes[op.row_id] = op.stash_columns
            when :update
              next_stashes[op.row_id] = []
            end

            # A prefix does not have to commit on its own: deferrable foreign
            # keys let a child precede its parent inside one transaction. Only
            # statement-time rules are enforced here; committability decides
            # which prefixes are valid transaction boundaries.
            if committable?(next_inserted, next_stashes) && callback_allows?(next_ops, next_stashes)
              unless seen.key?(next_stashes)
                seen[next_stashes] = true
                yield next_ops, next_stashes, new_stash_cells(state, next_stashes)
              end
            end

            walk.call(next_ops, next_inserted, next_stashes)
          end
        end

        walk.call([], [], state.dup)
      end

      def candidates(inserted, stashes, available)
        result = []
        live = available + inserted

        @model.rows.each do |row|
          if stashes[row.id] == :absent
            stash_options(row, live).each do |stash|
              result << Op.new(kind: :insert, row_id: row.id, stash_columns: stash)
            end
          elsif stashes[row.id].is_a?(Array) && stashes[row.id].any?
            # Filling every stashed cell at once is always at least as good
            # as partial fills, so updates restore the whole stash.
            result << Op.new(kind: :update, row_id: row.id, fill_columns: stashes[row.id])
          end
        end
        result
      end

      # Legal stash sets for inserting +row+ while parents in +live+ exist.
      def stash_options(row, live)
        units = stash_units(row)
        options = (0..units.size).flat_map { |n| units.combination(n).to_a }.map do |chosen|
          chosen.flatten.sort
        end.uniq

        options.select { |stash| structurally_writable?(row, stash, live) }
      end

      # Each nullable, deferrable outgoing FK is one stash unit. MATCH FULL
      # foreign keys stash all of their columns together. A non-deferrable
      # foreign key cannot be validated later in the transaction, so it is never
      # staged: its parent must already be present when the row is inserted.
      def stash_units(row)
        row.edges
          .select { |edge| edge.fk.deferrable && @model.stashable_edge?(row, edge) }
          .map { |edge| edge.columns.dup }
      end

      def structurally_writable?(row, stash, live)
        stash_set = stash.to_set

        # MATCH FULL groups are all or nothing
        row.edges.each do |edge|
          next unless edge.fk.match_full && edge.fk.columns.size > 1
          hit = edge.fk.columns & stash
          next if hit.empty?
          return false unless hit.sort == edge.fk.columns.sort
        end

        # NOT NULL columns and hard NOT NULL checks cannot be stashed
        return false if (@model.not_null_columns(row.table) & stash).any?
        return false if @model.hard_not_null_groups(row.table).any? { |group| (group & stash).any? }

        # max-NULL CHECK constraints
        @model.max_null_checks_for(row.table).each do |check|
          nulls = check[:columns].count { |column| stash_set.include?(column) || row.values[column].nil? }
          return false if nulls > check[:max]
        end

        # non-deferrable foreign keys are checked at statement time
        row.edges.each do |edge|
          next if edge.fk.deferrable
          next if edge.columns.all? { |column| stash_set.include?(column) }
          return false unless edge.resolved? && (edge.external || live.include?(edge.target_row_id))
        end

        true
      end

      def committable?(inserted, stashes)
        live = present_rows(stashes) + inserted
        @model.rows.each do |row|
          stash = stashes[row.id]
          next if stash == :absent
          stash_set = stash.to_set

          row.edges.each do |edge|
            next if edge.columns.all? { |column| stash_set.include?(column) }
            next if edge.resolved? && (edge.external || live.include?(edge.target_row_id))
            # an unresolved, non-stashed edge cannot validate at commit
            return false
          end
        end
        true
      end

      def callback_allows?(ops, stashes)
        return true unless @check_callback
        @check_callback.call(ops, stashes)
      end

      def new_stash_cells(previous_rows, new_rows)
        cells = []
        @model.rows.each do |row|
          after = new_rows[row.id] == :absent ? [] : new_rows[row.id]
          after.each do |column|
            next if row.values[column].nil?
            cells << CellRef.new(row.table, row.key, column)
          end
        end
        cells
      end

      def present_rows(rows)
        rows.reject { |_, stash| stash == :absent }.keys
      end

      def build_plan(state, came_from, cost)
        txs = []
        current = state
        until came_from[current].nil?
          previous, ops = came_from[current]
          txs << [ops, current]
          current = previous
        end
        txs.reverse!

        transactions = txs.each_with_index.map do |(ops, boundary), index|
          stashed_after = stashed_cells(boundary)
          TxPlan.new(index: index, ops: ops, stashed_after: stashed_after)
        end
        Plan.new(transactions: transactions, cost: cost, row_limit: @row_limit)
      end

      def stashed_cells(rows)
        cells = []
        @model.rows.each do |row|
          stash = rows[row.id]
          next unless stash.is_a?(Array)
          stash.each do |column|
            next if row.values[column].nil?
            cells << CellRef.new(row.table, row.key, column)
          end
        end
        cells
      end

      # Explains why the search could not reach the goal.
      def diagnose(reachable_states)
        ever_present = reachable_states.flat_map { |state| present_rows(state) }.uniq
        stuck_rows = @model.rows.reject { |row| ever_present.include?(row.id) }
        stuck_rows = @model.rows if stuck_rows.empty?

        reasons = []
        stuck_rows.each do |row|
          blockers_for(row).each { |reason| reasons << "#{row.table}(#{row.key.inspect}): #{reason}" }
        end

        rows = stuck_rows.map { |row| {table: row.table, key: row.key} }
        message = "No feasible handover within #{@row_limit} row operations per transaction"
        raise InfeasiblePlanError.new(message, rows: rows, reasons: reasons.uniq)
      end

      def blockers_for(row)
        reasons = []

        @model.hard_not_null_groups(row.table).each do |group|
          reasons << "CHECK constraint requires #{group.join(", ")} to be complete on every write"
        end

        row.edges.each do |edge|
          unless @model.stashable_edge?(row, edge)
            reasons << "foreign key #{edge.fk.name} on #{edge.columns.join(", ")} is not nullable"
            next
          end

          if edge.fk.match_full && edge.fk.columns.size > 1
            reasons << "MATCH FULL foreign key #{edge.fk.name} can only stage #{edge.columns.join(", ")} together"
          end

          unless edge.fk.deferrable
            reasons << "non-deferrable foreign key #{edge.fk.name} needs parent #{edge.fk.ref_table} before insert"
          end
        end

        @model.max_null_checks_for(row.table).each do |check|
          reasons << "CHECK limits NULL columns among #{check[:columns].join(", ")} to #{check[:max]}"
        end

        reasons
      end
    end
  end
end
