# frozen_string_literal: true

require 'set'

module AASM
  module Workflow
    # Plans numbered actions against local copies of the records.
    #
    # The plan first satisfies every committed delivery. Among plans that do
    # so it keeps the fewest actions. It explores in work-order order and stops
    # as soon as the optimal action count is reached, so equal-length plans are
    # settled by work-order number.
    #
    # Resource-sensitive states are deduplicated by an observable signature:
    # AASM states, tickets, held receipts, available slips and the record's own
    # custom signature. Two histories that cannot change a later guard are
    # merged even when they reached the same state by different action orders.
    class Planner
      Node = Struct.new(:world, :steps, :used, keyword_init: true)

      attr_reader :actions, :records, :commitments, :tickets, :slips, :bypass,
                  :suspended, :history, :diagnostics

      def initialize(actions:, records:, commitments: {}, goals: nil, tickets: 0, slips: {},
                     bypass: [], suspended: [], history: [], max_states: 50_000)
        @actions = normalize_actions(actions)
        @records = records.each_with_object({}) { |(key, record), result| result[key.to_s] = record }
        @commitments = normalize_commitments(goals || commitments)
        @tickets = tickets
        @slips = slips
        @bypass = bypass
        @suspended = suspended
        @history = history
        @max_states = max_states
        @diagnostics = []
        @history_failed = nil
        @visited = {}
        @best = nil
        @best_blocker_world = nil
        @best_blocker_progress = nil
      end

      def plan
        missing = @commitments.map { |commitment| commitment[:record] }.uniq
                          .reject { |key| @records.key?(key) }
        if missing.any?
          return Plan.blocked(
            world: initial_world,
            reason: :missing_record,
            blockers: [{ kind: :missing_record, record: missing.first }],
            diagnostics: @diagnostics
          )
        end

        base = initial_world
        history_steps, history_used = apply_history(base)
        if @history_failed
          return Plan.blocked(
            world: base,
            reason: :history_mismatch,
            steps: history_steps,
            blockers: [@history_failed],
            diagnostics: @diagnostics
          )
        end

        @lower_bound = unmet_commitments(base).length +
                       unmet_required_actions(base, history_steps).length
        dfs(base, history_steps, history_used)

        if @best
          return Plan.success(
            world: @best.world,
            steps: @best.steps,
            selected: disposable_actions(@best.steps),
            diagnostics: @diagnostics
          )
        end

        world = @best_blocker_world || base
        Plan.blocked(
          world: world,
          reason: :no_plan,
          steps: [],
          blockers: blocked_actions(world),
          diagnostics: @diagnostics
        )
      end

      private

      def dfs(world, steps, used)
        return if @visited.length >= @max_states

        key = [world.signature, used.to_a.sort]
        return if @visited[key]
        @visited[key] = true

        if complete?(world, steps)
          record_solution(Node.new(world: world, steps: steps, used: used))
          return
        end
        return if @best && steps.length >= @best.steps.length

        candidates = candidate_actions(world, steps, used)
        candidates.each do |action|
          child = attempt(world, action, steps, used)
          note_blocker_world(world)
          next unless child

          dfs(child.world, child.steps, child.used)
          break if optimal?(@best)
        end
      end

      # For a blocked report, prefer the explored state closest to the
      # committed end state. It gives the live guards that actually stop work,
      # not an early dead end.
      def note_blocker_world(world)
        progress = [unmet_commitments(world).length, -world.successful_count]
        better = @best_blocker_progress.nil? ||
                 (@best_blocker_progress <=> progress).positive?
        return unless better

        @best_blocker_progress = progress
        @best_blocker_world = world
      end

      def complete?(world, steps)
        unmet_commitments(world).empty? && unmet_required_actions(world, steps).empty?
      end

      def record_solution(node)
        return if node.steps.length < @lower_bound
        return if @best && !better_solution?(node)

        @best = node
      end

      def better_solution?(candidate)
        return true if candidate.steps.length < @best.steps.length

        candidate.steps.length == @best.steps.length &&
          work_order_better?(candidate.steps, @best.steps)
      end

      def work_order_better?(candidate, current)
        (candidate.map { |step| WorkOrder.key(step[:number]) } <=>
          current.map { |step| WorkOrder.key(step[:number]) }) == -1
      end

      def optimal?(best)
        best && best.steps.length == @lower_bound
      end

      # Candidate order is work-order order. Within a work order, a required
      # action must come before an optional one, then natural number order.
      def candidate_actions(world, steps, used)
        frontier_records(world).flat_map do |record_key|
          @actions.select do |action|
            action.record_key == record_key &&
              !used.include?(action.id) &&
              !used_historical?(steps, action) &&
              dependencies_met?(steps, action) &&
              event_available?(world, action)
          end.sort { |left, right| action_order(left, right) }
        end
      end

      def used_historical?(steps, action)
        steps.any? { |step| step[:action] == action.id && step[:historical] }
      end

      def action_order(left, right)
        return -1 if left.required? && !right.required?
        return 1 if right.required? && !left.required?

        WorkOrder.compare(left.number, right.number)
      end

      def dependencies_met?(steps, action)
        action.dependencies.all? do |dependency|
          steps.any? { |step| step[:action] == dependency && step[:result] == 'ok' }
        end
      end

      def event_available?(world, action)
        record = world.records[action.record_key]
        definition = record.class.aasm(action.machine).state_machine.events[action.event.to_sym]
        return false unless definition

        from = record.aasm(action.machine).current_state
        definition.transitions_from_state(from).any?
      rescue AASM::UnknownStateMachineError
        false
      end

      def attempt(world, action, steps, used)
        child_world = world.dup
        result = child_world.fire(action)

        unless result.ok
          @diagnostics << {
            kind: :rejected,
            at: steps.map { |step| step[:action] },
            action: action.id,
            record: action.record_key,
            machine: action.machine,
            event: action.event,
            result: result.result,
            failures: result.failures,
            binding: result.binding,
            trace: result.trace
          }
          return nil
        end

        Node.new(
          world: child_world,
          steps: steps + [step_from(action, result)],
          used: used | [action.id]
        )
      end

      def step_from(action, result)
        {
          action: action.id,
          number: action.number,
          required: action.required?,
          record: action.record_key,
          machine: action.machine,
          event: action.event,
          result: result.result.to_s,
          from: result.from,
          to: result.to,
          transition: result.transition,
          binding: result.binding,
          failures: result.failures,
          tickets_before: result.tickets_before,
          tickets_after: result.tickets_after,
          trace: result.trace,
          action_input: action.to_h
        }
      end

      # Open work orders in natural order, plus records with an unsatisfied
      # required action.
      def frontier_records(world)
        keys = unmet_commitments(world).map { |commitment| commitment[:record] }
        keys.concat(unmet_required_actions(world, []).map(&:record_key))
        keys.uniq.sort { |left, right| WorkOrder.compare(left, right) }
      end

      def unmet_commitments(world)
        @commitments.reject { |commitment| commitment_met?(world, commitment) }
      end

      def unmet_required_actions(world, steps)
        @actions.select(&:required?).reject do |action|
          world.successful?(action.id) || action_satisfied_by_steps?(action, steps)
        end
      end

      def commitment_met?(world, commitment)
        record = world.records[commitment[:record]]
        return false unless record
        record.aasm(commitment[:machine]).current_state == commitment[:state]
      end

      def action_satisfied_by_steps?(action, steps)
        expected = action.metadata[:to] || action.metadata['to']
        return false unless expected
        return true if @commitments.any? do |commitment|
          commitment[:record] == action.record_key &&
            commitment[:machine] == action.machine &&
            commitment[:state] == expected.to_s.to_sym
        end
        steps.any? do |step|
          step[:record] == action.record_key &&
            step[:machine] == action.machine &&
            step[:to].to_s == expected.to_s
        end
      end

      def disposable_actions(steps)
        steps.reject { |step| step[:historical] }.map { |step| step[:action] }
      end

      def blocked_actions(world)
        @actions.each_with_object([]) do |action, reports|
          next unless pending?(world, action)

          probe = world.dup
          result = probe.fire(action)
          next if result.ok

          record = probe.records[action.record_key]
          reports << {
            kind: :blocked_action,
            action: action.id,
            record: action.record_key,
            machine: action.machine,
            event: action.event,
            from: result.from,
            result: result.result,
            failures: result.failures,
            guards: guard_details(record, action),
            binding: result.binding || binding_for(record, action),
            dependencies: action.dependencies,
            tickets: probe.tickets
          }
        end
      end

      # A work order is pending while its commitment is open, or when a
      # required action for it has not succeeded.
      def pending?(world, action)
        targeted = action.metadata[:to] || action.metadata['to']
        target = world.records[action.record_key]
        return false if targeted && target && target.aasm(action.machine).current_state == targeted.to_s.to_sym

        commitment = @commitments.find do |item|
          item[:record] == action.record_key && item[:machine] == action.machine
        end
        # A withdrawn bypass is itself the evidence of why the alternative
        # route is unavailable, even if another action already reached the
        # commitment's target state.
        return true if action.bypass? && world.bypass_withdrawn?(action.record_key, action.machine)
        return false if commitment && commitment_met?(world, commitment)
        return true if commitment

        return true if action.required? && !world.successful?(action.id)
        return true if optional_dependency_pending?(world, action)

        false
      end

      # A dependency of a pending route stays reportable even if the record's
      # own target state was already reached by another action. The bypass in
      # this example is the signature-consuming alternative for the same
      # commitment; when it is withdrawn, its own state is the evidence.
      def optional_dependency_pending?(world, action)
        return false if world.successful?(action.id)
        @actions.any? do |candidate|
          candidate.dependencies.include?(action.id) && pending?(world, candidate)
        end
      end

      # A route can be blocked by an action that is not itself the open
      # commitment, but is the only dependency of one (for example a bypass
      # action whose target state has already been reached by a normal
      # verify). Report it so the block is explainable.
      def dependency_of_pending?(world, action)
        @actions.any? do |candidate|
          candidate.dependencies.include?(action.id) &&
            pending?(world, candidate) &&
            !world.successful?(action.id)
        end
      end

      def guard_details(record, action)
        return [] unless record.respond_to?(:workflow_guard_failures)
        record.workflow_guard_failures(action.machine, action.event)
      end

      def binding_for(record, action)
        option = if record.respond_to?(:workflow_binding_event)
                   record.workflow_binding_event(action.machine, action.event)
                 end
        option && { event: option.to_sym, machine: action.machine }
      end

      def initial_world
        World.build(
          records: @records,
          tickets: @tickets,
          slips: @slips,
          recorder: Recorder.new,
          bypass: @bypass,
          suspended: @suspended,
          history: @history
        )
      end

      # Replays stocktake attempts before planning. A declared rejection must
      # fail again for the stated guard; rewriting it into a success would
      # erase the very evidence the stocktake records.
      def apply_history(world)
        steps = []
        used = Set.new
        @history.each do |entry|
          action = action_for_history(entry)
          unless action
            @history_failed = { kind: :history_unknown_action, entry: entry }
            return [steps, used]
          end

          result = world.fire(action)
          steps << step_from(action, result).merge(historical: true)
          expected_result = entry[:expected] || entry[:result]

          if expected_result && expected_result.to_sym == :rejected && result.ok
            @history_failed = {
              kind: :history_result_mismatch,
              action: action.id,
              expected: 'rejected',
              actual: result.result,
              guard: entry[:guard] || entry[:guard_name]
            }
            return [steps, used]
          end
          next if result.ok

          expected_guard = entry[:guard] || entry[:guard_name]
          if expected_guard && !failure_matches?(result, expected_guard)
            @history_failed = {
              kind: :history_guard_mismatch,
              action: action.id,
              expected_guard: expected_guard.to_s,
              actual_failures: result.failures
            }
            return [steps, used]
          end
          if expected_result && expected_result.to_sym != result.result
            @history_failed = {
              kind: :history_result_mismatch,
              action: action.id,
              expected: expected_result.to_s,
              actual: result.result
            }
            return [steps, used]
          end
        end
        [steps, used]
      end

      def failure_matches?(result, expected_guard)
        expected = expected_guard.to_s
        return true if result.failures.map(&:to_s).include?(expected)

        result.trace.any? do |event|
          next false unless event[:kind] == :guard && !event[:result]
          subject = event[:subject].to_s
          subject == expected || subject.start_with?("#{expected}@")
        end
      end

      def action_for_history(entry)
        hash = entry.respond_to?(:to_h) ? entry.to_h : entry
        number = (hash[:action] || hash[:number])&.to_s
        @actions.find { |action| action.id == number }
      end

      def normalize_actions(actions)
        Array(actions).map do |entry|
          hash = entry.respond_to?(:to_h) ? entry.to_h : entry
          Action.new(
            number: hash.fetch(:number),
            record: (hash[:record] || hash[:record_key]).to_s,
            machine: (hash[:machine] || :default).to_sym,
            event: hash.fetch(:event),
            required: !!hash[:required],
            expected: hash[:expected],
            bypass: !!hash[:bypass],
            dependencies: Array(hash[:dependencies]).map(&:to_s),
            labels: Array(hash[:labels]).map(&:to_s),
            metadata: hash[:metadata] || {}
          )
        end
      end

      def normalize_commitments(commitments)
        case commitments
        when Hash
          commitments.each_with_object([]) do |(record, value), result|
            case value
            when Hash
              value.each_pair do |machine, state|
                result << { record: record.to_s, machine: (machine || :default).to_sym,
                            state: state.to_s.to_sym }
              end
            when Symbol, String
              result << { record: record.to_s, machine: :default, state: value.to_sym }
            end
          end
        when Array
          commitments.map do |entry|
            {
              record: (entry[:record] || entry[:key]).to_s,
              machine: (entry[:machine] || :default).to_sym,
              state: entry[:state].to_s.to_sym
            }
          end
        else
          []
        end
      end
    end
  end
end
