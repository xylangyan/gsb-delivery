# frozen_string_literal: true

require_relative "model"
require_relative "replay"

module Dispatch
  # A fully decided sending plan: the global entry sequence of original items
  # and the approved window assigned to each signed block, with its total fee.
  class Plan
    attr_reader :work_order, :sequence, :assignments, :cost, :replay,
                :assignment_tie_key

    def initialize(work_order:, sequence:, assignments:, cost:, replay:, assignment_tie_key:)
      @work_order = work_order
      @sequence = sequence
      @assignments = assignments
      @cost = cost
      @replay = replay
      @assignment_tie_key = assignment_tie_key
    end

    def events
      @replay.events
    end

    def feasible?
      events.all?(&:placed?) && receipt_complete?
    end

    def receipt_complete?
      @work_order.items.all? do |item|
        event = events.find { |e| e.item_id == item.id && e.placed? }
        event && event.normalized_hit == item.normalized_signed_path
      end
    end

    def window_for_item(item_id)
      item = @work_order.item(item_id)
      block_id = item.group_id || item.id
      @assignments[block_id]
    end

    def tie_key
      sequence_key = @sequence.map { |item_id| @work_order.item(item_id).approval_index }
      [sequence_key, @assignment_tie_key]
    end

    def to_h
      {
        ticket: @work_order.ticket,
        cost_mode: @work_order.cost_mode,
        total_cost: @cost,
        sequence: @sequence,
        assignments: @assignments,
        tie_key: tie_key,
        events: events.map(&:to_h)
      }
    end
  end

  class PlanResult
    attr_reader :plan, :sequences_evaluated, :feasible_sequence_count, :stats

    def initialize(plan:, sequences_evaluated:, feasible_sequence_count:, stats: {})
      @plan = plan
      @sequences_evaluated = sequences_evaluated
      @feasible_sequence_count = feasible_sequence_count
      @stats = stats
    end

    def feasible?
      !@plan.nil?
    end
  end

  # Optimizes the sending plan over the approval sheet.
  #
  # The only freedom that changes ZIP naming is the order in which whole
  # originals enter the frozen write port; window assignment only carries
  # fees. The exhaustive solver enumerates every constraint/group-valid
  # sequence (small batches) and picks the minimum total window cost, using
  # the approval sheet's original order as the tie-break.
  class Planner
    def initialize(work_order)
      @work_order = work_order
    end

    def exhaustive
      sequences = SequenceEnumerator.new(@work_order).each.to_a
      feasible_count = 0
      best = nil

      sequences.each do |sequence|
        replay = Replay.new
        sequence.each do |item_id|
          replay.place(@work_order.item(item_id))
        end

        next unless replay.events.all?(&:placed?)
        next unless receipts_satisfied?(replay)

        feasible_count += 1
        assignment, cost, assignment_key = CostOptimizer.best_assignment(@work_order, sequence)
        candidate = Plan.new(
          work_order: @work_order,
          sequence: sequence,
          assignments: assignment,
          cost: cost,
          replay: replay,
          assignment_tie_key: assignment_key
        )
        best = candidate if better?(candidate, best)
      end

      PlanResult.new(
        plan: best,
        sequences_evaluated: sequences.size,
        feasible_sequence_count: feasible_count
      )
    end

    private

    def receipts_satisfied?(replay)
      @work_order.items.all? do |item|
        event = replay.events.find { |e| e.item_id == item.id && e.placed? }
        event && event.normalized_hit == item.normalized_signed_path
      end
    end

    def better?(candidate, current)
      return true if current.nil?
      return candidate.cost < current.cost if candidate.cost != current.cost
      (candidate.tie_key <=> current.tie_key).negative?
    end
  end

  # Enumerates global item sequences that respect signed-group contiguity
  # (each group is one indivisible block), must-be-first flags and ticketed
  # before/after ordering constraints.
  class SequenceEnumerator
    def initialize(work_order)
      @work_order = work_order
      @blocks = work_order.blocks
    end

    def each
      return enum_for(:each) unless block_given?

      block_orders = @blocks.permutation.to_a
      block_orders.each do |block_order|
        permutation_lists = block_order.map { |block| block.member_ids.permutation.to_a }
        # Cartesian product of each block's internal member orders; every
        # choice is aligned with `block_order`.
        internal_choices = permutation_lists.reduce([[]]) do |accumulator, permutations|
          accumulator.flat_map { |prefix| permutations.map { |order| prefix + [order] } }
        end
        internal_choices.each do |internal_choice|
          sequence = block_order.zip(internal_choice).flat_map { |_block, members| members }
          yield sequence if constraints_satisfied?(sequence)
        end
      end
    end

    private

    def constraints_satisfied?(sequence)
      positions = sequence.each_with_object({}) { |item_id, map| map[item_id] = sequence.index(item_id) }

      @work_order.items.each do |item|
        return false if item.must_be_first && positions[item.id] != 0
      end

      @work_order.constraints.each do |constraint|
        case constraint.kind
        when :first
          target = constraint.id || constraint.before_id
          return false if positions[target] != 0
        when :before
          return false if positions[constraint.before_id] >= positions[constraint.after_id]
        end
      end
      true
    end
  end

  # Picks the cheapest window assignment for a fixed sequence. Window choice
  # cannot affect the ZIP (the port registry is driven solely by entry
  # order), so this is a pure fee optimization with an approval-order
  # tie-break.
  class CostOptimizer
    def self.best_assignment(work_order, sequence)
      block_ids = work_order.blocks.map(&:id)
      windows = work_order.windows
      best = nil

      assignments_for(block_ids, windows).each do |assignment|
        cost = total_cost(work_order, assignment)
        tie_key = block_ids.map { |block_id| work_order.window(assignment[block_id]).approval_index }
        candidate_key = [cost, tie_key]
        if best.nil? || (candidate_key <=> best[:key]).negative?
          best = { assignment: assignment, cost: cost, key: candidate_key, tie_key: tie_key }
        end
      end

      [best[:assignment], best[:cost], best[:tie_key]]
    end

    def self.assignments_for(block_ids, windows)
      return [{}] if block_ids.empty?
      window_ids = windows.map(&:id)
      window_ids.repeated_permutation(block_ids.size).map do |choices|
        block_ids.zip(choices).to_h
      end
    end

    def self.total_cost(work_order, assignment)
      case work_order.cost_mode
      when "flat"
        assignment.values.uniq.sum { |window_id| work_order.window(window_id).cost }
      when "per_block"
        assignment.sum { |block_id, window_id| work_order.window(window_id).cost }
      end
    end
  end

  # Goal-directed backtracking planner for long batches. At each step an
  # original can only be placed while its frozen-port hit already equals its
  # receipt path (and the PathSet accepts the role); this is a necessary and
  # sufficient condition for any all-sign-offs-readable sequence. The search
  # keeps rehearsal state transactional and memoises dead states by the
  # remaining originals plus an occupancy fingerprint, so it never seals a
  # package per ordering.
  class FamilySearch
    DEFAULT_NODE_LIMIT = 200_000

    def initialize(work_order, node_limit: DEFAULT_NODE_LIMIT)
      @work_order = work_order
      @node_limit = node_limit
      @nodes = 0
      @dead_states = Set.new
    end

    def solve
      replay = Replay.new
      sequence = []
      result = search(replay, sequence)
      return nil unless result

      assignment, cost, tie_key = CostOptimizer.best_assignment(@work_order, sequence)
      Plan.new(
        work_order: @work_order,
        sequence: sequence,
        assignments: assignment,
        cost: cost,
        replay: replay,
        assignment_tie_key: tie_key
      )
    end

    attr_reader :nodes

    private

    def search(replay, sequence)
      return sequence if sequence.size == @work_order.item_ids.size
      return nil if (@nodes += 1) > @node_limit

      remaining = @work_order.item_ids - sequence
      fingerprint = state_fingerprint(replay, remaining)
      return nil if @dead_states.include?(fingerprint)

      candidates = eligible_candidates(replay, sequence, remaining)
      candidates.sort_by { |item| item.approval_index }.each do |item|
        snapshot = replay.snapshot
        event = replay.place(item)
        sequence << item.id
        if event.placed? && event.normalized_hit == item.normalized_signed_path
          found = search(replay, sequence)
          return found if found
        end
        sequence.pop
        replay.restore(snapshot)
      end

      @dead_states << fingerprint
      nil
    end

    def eligible_candidates(replay, sequence, remaining)
      placed = sequence.to_set
      remaining_ids = remaining

      remaining_ids.filter_map do |item_id|
        item = @work_order.item(item_id)
        next unless constraints_ready?(item, placed, sequence)
        next unless group_continuity_ok?(item, sequence)
        preview = replay.preview(item)
        next unless preview[:eligible_for_receipt]
        item
      end
    end

    def constraints_ready?(item, placed, sequence)
      return false if item.must_be_first && !sequence.empty?
      @work_order.constraints.each do |constraint|
        case constraint.kind
        when :before
          next unless constraint.after_id == item.id
          return false unless placed.include?(constraint.before_id)
        when :first
          target = constraint.id || constraint.before_id
          return false if target == item.id && !sequence.empty?
        end
      end
      true
    end

    def group_continuity_ok?(item, sequence)
      return true unless item.group_id

      group = @work_order.group(item.group_id)
      placed_members = group.member_ids.count { |member_id| sequence.include?(member_id) }
      return true if placed_members.zero?

      # While a signed group block is open its remaining members must follow
      # consecutively; no outside original may enter between them.
      group.member_ids.include?(item.id)
    end

    def state_fingerprint(replay, remaining)
      files = replay.path_set.instance_variable_get(:@known_files).to_a.sort
      directories = replay.path_set.instance_variable_get(:@known_directories).to_a.sort
      [remaining.sort, files, directories].hash
    end
  end
end
