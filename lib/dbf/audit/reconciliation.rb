# frozen_string_literal: true

require 'set'

module DBF
  module Audit
    # Solves which real outcomes are compatible with a ledger. Each logical
    # cell starts with a domain: a recorded T is {true}, a recorded F is
    # {false}, and a blank is {true, false}. Consecutive shifts joined without
    # a re-inspection permission share one variable, so an unpermitted gate can
    # only carry its prior result forward. Paper slips then constrain the
    # passing sets, and every surviving assignment is one valid history.
    class Reconciliation
      # @param ledger [Ledger]
      def initialize(ledger)
        @ledger = ledger
        @gates = ledger.gates
        @shifts = ledger.shifts
        @item_numbers = ledger.item_numbers
        validate_coverage
        @joint = CarryOverSolver.new(ledger, @shifts)
        @standalone = {}
      end

      # @return [Boolean] whether one history explains every shift together
      def feasible?
        !joint_histories.empty?
      end

      # @return [Array<History>] every history spanning all shifts
      def joint_histories
        @joint.histories
      end

      # Per-shift reconciliation using only that shift's own DBF cells and
      # slips, with no carry-over or re-inspection scope applied. A reading can
      # be feasible on its own yet fail to meet another shift in a shared
      # history.
      def standalone(shift)
        shift = shift.to_sym
        @standalone[shift] ||= ShiftView.new(@ledger, shift, Solver.new(@ledger, [shift]))
      end

      # Classifies every item at one shift:
      # :both_pass  - every joint history has all gates passed
      # :must_fail  - every joint history has at least one gate failed
      # :pending    - some histories pass both gates, others do not
      #
      # @return [Hash] classification => Set of item numbers
      def classification(shift)
        ensure_feasible
        shift = shift.to_sym
        groups = Hash.new { |hash, key| hash[key] = Set.new }
        @item_numbers.each { |item_number| groups[classify_item(shift, item_number)] << item_number }
        groups
      end

      # Minimum and maximum total units among the items that pass every gate in
      # a shift, each paired with the history that realizes it.
      #
      # @return [Hash] :min, :max, :min_witness, :max_witness
      def unit_range(shift)
        ensure_feasible
        shift = shift.to_sym
        extremes = joint_histories.map { |history| unit_total(shift, history) }
        min_pair = extremes.min_by(&:first)
        max_pair = extremes.max_by(&:first)
        {min: min_pair.first, max: max_pair.first,
         min_witness: min_pair.last, max_witness: max_pair.last}
      end

      # A joint history in which the item passes every gate and one in which it
      # does not, proving the item is genuinely undecided rather than unknown
      # because the ledger is inconsistent.
      #
      # @return [Hash] :pass_witness, :fail_witness
      def pending_witnesses(shift, item_number)
        ensure_feasible
        shift = shift.to_sym
        pass = joint_histories.find { |history| history.both_pass?(shift, item_number, @gates) }
        fail = joint_histories.find { |history| !history.both_pass?(shift, item_number, @gates) }
        {pass_witness: pass, fail_witness: fail}
      end

      # Why no single history explains all shifts. Each blocker names the
      # recorded field, paper slip, or re-inspection scope that cannot be
      # satisfied jointly. Empty when the ledger is feasible.
      #
      # @return [Array<Hash>]
      def blockers
        return [] if feasible?

        blockers = record_conflicts
        blockers + slip_blockers
      end

      # Compact, machine-readable report for all shifts at once. Every witness
      # is a full history, so the same real experience covers both shifts.
      def summary
        report = {feasible: feasible?, shifts: {}}
        @shifts.each do |shift|
          report[:shifts][shift] = shift_report(shift) if feasible?
        end
        report[:blockers] = blockers unless feasible?
        report
      end

      private

      def unit_total(shift, history)
        passing = history.both_pass_items(shift, @item_numbers, @gates)
        [passing.sum { |item_number| units(item_number) }, history]
      end

      def classify_item(shift, item_number)
        if always? { |history| history.both_pass?(shift, item_number, @gates) }
          :both_pass
        elsif never? { |history| history.both_pass?(shift, item_number, @gates) }
          :must_fail
        else
          :pending
        end
      end

      def shift_report(shift)
        groups = classification(shift)
        range = unit_range(shift)
        witnesses = groups[:pending].to_h do |item_number|
          [item_number, pending_witnesses(shift, item_number)]
        end
        {
          classification: groups.transform_values(&:to_a),
          units: {min: range[:min], max: range[:max]},
          unit_witnesses: {min: range[:min_witness], max: range[:max_witness]},
          pending_witnesses: witnesses
        }
      end

      def record_conflicts
        @joint.empty_domains.map do |chain|
          {
            kind: :field,
            item: chain[:item],
            gate: chain[:gate],
            shifts: chain[:shifts],
            recorded: chain[:recorded],
            reason: :conflicting_results_without_reinspection
          }
        end
      end

      def slip_blockers
        without_slips = CarryOverSolver.ignoring_slips(@ledger, @shifts)
        return [] unless without_slips.feasible?

        core = minimal_slip_core
        core.map do |slip|
          pass_bounds = without_slips.pass_count_bounds(slip.shift, slip.gate, @item_numbers)
          total = @item_numbers.size
          achievable =
            if slip.pass?
              pass_bounds
            else
              {min: total - pass_bounds[:max], max: total - pass_bounds[:min]}
            end

          {
            kind: :slip,
            shift: slip.shift,
            gate: slip.gate,
            result: slip.result,
            source: slip.source,
            slip: slip.named? ? {items: slip.items.to_a.sort} : {count: slip.count},
            reason: :slips_conflict_under_carry_over,
            conflicting_slips: core.map { |other| slip_ref(other) },
            achievable:,
            reinspection_scope: unpermitted_links(slip)
          }
        end
      end

      # Inclusion-minimal set of slips already unsatisfiable together, so the
      # blocker names the exact manifests that cannot meet in one history
      # rather than every slip on the ledger.
      def minimal_slip_core
        core = @ledger.slips.dup
        core.each do |slip|
          candidate = core - [slip]
          if CarryOverSolver.with_slips(@ledger, @shifts, candidate).histories.empty?
            core = candidate
          end
        end
        core
      end

      def slip_ref(slip)
        reference = {shift: slip.shift, gate: slip.gate, result: slip.result}
        slip.named? ? reference.merge(items: slip.items.to_a.sort) : reference.merge(count: slip.count)
      end

      def unpermitted_links(slip)
        @item_numbers.filter_map do |item_number|
          next if @ledger.permitted?(item_number, slip.gate)

          {item: item_number, gate: slip.gate}
        end
      end

      def validate_coverage
        @shifts.each { |shift| ensure_full_coverage(shift) }
      end

      def ensure_full_coverage(shift)
        present = @ledger.entries(shift).map(&:item_number).to_set
        missing = @item_numbers.reject { |item_number| present.include?(item_number) }
        raise DBF::Error, "shift #{shift} is missing entries for #{missing.sort.join(', ')}" unless missing.empty?
      end

      def units(item_number)
        @ledger.units_of(item_number) || 0
      end

      def always?
        joint_histories.all? { |history| yield(history) }
      end

      def never?
        joint_histories.none? { |history| yield(history) }
      end

      def ensure_feasible
        raise DBF::Error, "no shared history exists; see #blockers" unless feasible?
      end

      # A single shift solved on its own evidence.
      class ShiftView
        attr_reader :histories

        def initialize(ledger, shift, solver)
          @shift = shift
          @gates = ledger.gates
          @histories = solver.histories
          @item_numbers = ledger.item_numbers
        end

        def feasible?
          !@histories.empty?
        end

        def classification
          groups = Hash.new { |hash, key| hash[key] = Set.new }
          @item_numbers.each { |item_number| groups[classify(item_number)] << item_number }
          groups
        end

        def passing_gate_options(gate)
          @histories.map { |history| history.items_passing_gate(@shift, gate, @item_numbers).sort }.uniq
        end

        private

        def classify(item_number)
          if @histories.all? { |history| history.both_pass?(@shift, item_number, @gates) }
            :both_pass
          elsif @histories.none? { |history| history.both_pass?(@shift, item_number, @gates) }
            :must_fail
          else
            :pending
          end
        end
      end
    end
  end
end
