# frozen_string_literal: true

module GsbHandoff
  # The chosen legal supplement and its optimization trace.
  class Solution
    attr_reader :feasible, :supplement, :selected_permits, :cost,
                :tie_key, :stats, :required_slots, :uncovered_slots, :reason

    def initialize(feasible:, supplement: nil, selected_permits: [], cost: nil,
                   tie_key: nil, stats: {}, required_slots: [], uncovered_slots: [], reason: nil)
      @feasible = feasible
      @supplement = supplement
      @selected_permits = selected_permits
      @cost = cost
      @tie_key = tie_key
      @stats = stats
      @required_slots = required_slots
      @uncovered_slots = uncovered_slots
      @reason = reason
    end

    def feasible?
      @feasible
    end

    def to_h
      {
        'feasible' => @feasible,
        'cost' => @cost,
        'tie_break_key' => @tie_key,
        'selected_permits' => @selected_permits.map { |p| { 'seq' => p.seq, 'id' => p.id, 'kind' => p.kind, 'cost' => p.cost } },
        'supplement' => @supplement&.to_h,
        'stats' => @stats,
        'required_slots' => @required_slots.map { |no, field| { 'record_no' => no, 'field' => field } },
        'uncovered_slots' => @uncovered_slots.map { |no, field| { 'record_no' => no, 'field' => field } },
        'reason' => @reason,
      }
    end
  end

  # Finds the lowest-cost legal permit selection whose one supplement
  # approves every shift.  Equal costs break by registration order
  # (lexicographic compare of the selected registration sequences).
  #
  # Scale rule: the combinatorial search only touches permits that
  # cover records implicated by the base replay's discrepancies (the
  # few same-name groups).  The thousands of routine non-conflicting
  # records and their permits are registered and bound but never enter
  # the combination enumeration.
  class Optimizer
    def initialize(suite, registry, replay:, primary_document:)
      @suite = suite
      @registry = registry
      @replay = replay
      @primary_document = primary_document
    end

    def solve
      base_reports = @replay.run_suite(@suite, {}, skip_scale: true)
      base_passed = base_reports.all?(&:passed?)

      implicated = implicated_records(base_reports)
      required_slots = extract_required_slots(base_reports)

      if base_passed
        supplement = build_supplement([], {})
        return Solution.new(
          feasible: true, supplement: supplement, selected_permits: [], cost: 0,
          tie_key: [0, []], stats: empty_stats(base_reports, implicated, []),
          required_slots: [], uncovered_slots: []
        )
      end

      active = @registry.permits.select do |permit|
        permit.entries.any? { |entry| implicated.include?(entry.record_no) }
      end
      active_ids = active.map(&:id)

      uncovered = required_slots.reject do |slot|
        @registry.covering(slot[0], slot[1]).any?
      end

      best = nil
      subsets_enumerated = 0
      gate_runs = 0
      conflict_subsets = 0

      enumerate(active) do |selected|
        subsets_enumerated += 1
        _by_slot, conflicts = @registry.overlap_report(selected)
        if conflicts.any?
          conflict_subsets += 1
          next
        end

        overrides = {}
        selected.each do |permit|
          permit.entries.each do |entry|
            overrides[[entry.record_no, entry.field]] ||= entry.value
          end
        end

        gate_runs += 1
        reports = @replay.run_suite(@suite, overrides, skip_scale: true)
        next unless reports.all?(&:passed?)

        cost = selected.sum(&:cost)
        tie_key = [cost, selected.map(&:seq).sort]
        candidate = [cost, tie_key, selected, overrides]
        if best.nil? || (tie_key <=> best[1]).negative?
          best = candidate
        end
      end

      stats = {
        'registry_permit_count' => @registry.size,
        'implicated_record_count' => implicated.size,
        'active_permit_count' => active.size,
        'active_permit_ids' => active_ids,
        'subsets_enumerated' => subsets_enumerated,
        'consistent_gate_runs' => gate_runs,
        'overlap_conflict_subsets' => conflict_subsets,
        'routine_permits_excluded' => @registry.size - active.size,
      }

      if best.nil?
        return Solution.new(
          feasible: false, stats: stats, required_slots: required_slots,
          uncovered_slots: uncovered,
          reason: uncovered.any? ? 'no registered permit covers a required time field' : 'no permit selection produces a supplement that passes every shift'
        )
      end

      cost, tie_key, selected, overrides = best
      supplement = build_supplement(selected, overrides)
      Solution.new(
        feasible: true, supplement: supplement, selected_permits: selected,
        cost: cost, tie_key: tie_key, stats: stats,
        required_slots: required_slots, uncovered_slots: []
      )
    end

    # Replays the full suite with the intact solution's selected
    # permits minus one revoked permit, and returns the first shift /
    # time / field-or-record that can no longer be approved.
    def diagnose_revocation(solution, revoked_permit_id)
      revoked = @registry[revoked_permit_id]
      raise KeyError, "unknown permit #{revoked_permit_id}" unless revoked

      remaining = solution.selected_permits.reject { |permit| permit.id == revoked_permit_id }
      overrides = {}
      remaining.each do |permit|
        permit.entries.each { |entry| overrides[[entry.record_no, entry.field]] ||= entry.value }
      end

      reports = @replay.run_suite(@suite, overrides, mode: :outbound)
      failing_report = reports.find { |report| !report.passed? }
      first_step = failing_report&.first_failure

      {
        'revoked_permit' => revoked_permit_id,
        'revoked_permit_was_selected' => solution.selected_permits.any? { |p| p.id == revoked_permit_id },
        'remaining_permits' => remaining.map(&:id),
        'all_reports' => reports.map(&:to_h),
        'first_failure_shift_id' => failing_report&.shift_id,
        'first_failure' => first_step&.to_h,
      }
    end

    private

    def enumerate(permits, index: 0, selected: [], cost: 0, &block)
      if index == permits.size
        block.call(selected.dup)
        return
      end

      permit = permits[index]
      # Exclude branch.
      enumerate(permits, index: index + 1, selected: selected, cost: cost, &block)
      # Include branch; positive/non-negative costs make pruning safe
      # against the current best.
      enumerate(permits, index: index + 1, selected: selected + [permit], cost: cost + permit.cost, &block)
    end

    def implicated_records(base_reports)
      records = Set.new
      base_reports.each do |report|
        report.step_reports.each do |step|
          diff = step.first_diff
          next unless diff

          records << diff['record_no'] if diff['record_no']
          (diff['expected'] || {})['record_no'] and records << diff['expected']['record_no']
          (diff['actual'] || {})['record_no'] and records << diff['actual']['record_no']
          (diff['binding'] || {})['record_no'] and records << diff['binding']['record_no']
        end
      end
      records.compact.to_a.sort
    end

    def extract_required_slots(base_reports)
      slots = Set.new
      base_reports.each do |report|
        report.step_reports.each do |step|
          diff = step.first_diff
          next unless diff

          case diff['kind']
          when 'missing_member'
            if diff['record_no'] && SUPPLEMENT_FIELDS.include?(diff['field'].to_s)
              slots << [diff['record_no'], diff['field']]
            end
          when 'order_mismatch', 'field_mismatch'
            exp = diff['expected'] || {}
            field = diff['field']
            if exp['record_no'] && SUPPLEMENT_FIELDS.include?(field.to_s)
              slots << [exp['record_no'], field]
            elsif exp['record_no']
              # Creation time is the native tie-breaker that survives
              # equal name/path lengths; restoring it fixes order.
              slots << [exp['record_no'], 'created_at']
            end
          end
        end
      end
      slots.to_a.sort
    end

    def build_supplement(selected, overrides)
      entries = overrides.map do |(record_no, field), value|
        binding = @primary_document.binding_for(record_no)
        coordinate = binding ? binding.coordinate : nil
        source = selected.find { |p| p.covers?(record_no, field) }
        SupplementEntry.new(
          record_no: record_no,
          field: field,
          value: value,
          binding: coordinate,
          source_permit: source&.id
        )
      end.sort_by { |e| [e.record_no, e.field] }

      Supplement.new(
        entries: entries,
        standard_file: @suite.shifts.first&.artifact,
        clock_anchor_unix: @suite.clock_anchor_unix
      )
    end

    def empty_stats(base_reports, implicated, active)
      {
        'registry_permit_count' => @registry.size,
        'implicated_record_count' => implicated.size,
        'active_permit_count' => active.size,
        'subsets_enumerated' => 1,
        'note' => 'empty supplement already passes every shift',
      }
    end
  end
end
