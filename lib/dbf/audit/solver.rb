# frozen_string_literal: true

module DBF
  module Audit
    # Enumerates every outcome assignment compatible with one set of shifts.
    # The base solver treats each shift independently; CarryOverSolver joins
    # consecutive shifts that lack a re-inspection permission into one
    # variable.
    class Solver # :nodoc:
      attr_reader :empty_domains

      # @param slips [Array, nil] nil uses every ledger slip in scope; an empty
      #   array ignores the manifests; a subset enforces only those slips.
      def initialize(ledger, shifts, slips: nil)
        @ledger = ledger
        @gates = ledger.gates
        @shifts = shifts.map(&:to_sym)
        @item_numbers = ledger.item_numbers
        @slips = slips.nil? ? scoped_slips(ledger.slips) : scoped_slips(slips)
        @entry_index = build_entry_index
        @empty_domains = []
        @chains_by_item_gate = build_chains
        apply_named_slips
        @histories = enumerate
      end

      def self.ignoring_slips(ledger, shifts)
        new(ledger, shifts, slips: [])
      end

      def self.with_slips(ledger, shifts, slips)
        new(ledger, shifts, slips:)
      end

      def histories
        @histories
      end

      def feasible?
        !@histories.empty?
      end

      # Smallest and largest achievable number of passing items at one gate
      # across every history this solver allows.
      def pass_count_bounds(shift, gate, items)
        counts = @histories.map do |history|
          history.items_passing_gate(shift.to_sym, gate, items).size
        end
        {min: counts.min, max: counts.max}
      end

      private

      def scoped_slips(slips)
        slips.select { |slip| @shifts.include?(slip.shift) }
      end

      def build_entry_index
        @ledger.entries.each_with_object({}) do |entry, index|
          index[[entry.shift, entry.item_number]] = entry
        end
      end

      def build_chains
        item_gate_pairs.each_with_object({}) do |(item, gate), table|
          table[[item, gate]] = chains_for(item, gate)
        end
      end

      def item_gate_pairs
        @item_numbers.product(Array(0...@gates))
      end

      def chains_for(item, gate)
        chains = @shifts.map { |shift| build_chain(shift, item, gate) }
        chain_groups(chains, item, gate)
      end

      # Each shift stays its own variable when solved independently.
      def chain_groups(chains, _item, _gate)
        chains
      end

      def build_chain(shift, item, gate)
        entry = @entry_index.fetch([shift, item])
        recorded = entry.gate_state(gate)
        domain =
          case recorded
          when :true then [true]
          when :false then [false]
          else [true, false]
          end
        Chain.new(item: item, gate: gate, shifts: [shift], domain: domain,
                  recorded: recorded == :blank ? {} : {shift => recorded})
      end

      def apply_named_slips
        @slips.select(&:named?).each { |slip| apply_named_slip(slip) }
      end

      def apply_named_slip(slip)
        required_domain = slip.pass? ? [true] : [false]
        slip.items.each { |item| constrain_to_slip(slip, item, required_domain) }
      end

      def constrain_to_slip(slip, item, required_domain)
        unless @item_numbers.include?(item)
          raise DBF::Error, "paper slip names unknown item #{item}"
        end

        chain = chain_at(slip.shift, item, slip.gate)
        chain.domain = chain.domain & required_domain
      end

      def chain_at(shift, item, gate)
        @chains_by_item_gate.fetch([item, gate]).find { |chain| chain.shifts.include?(shift) }
      end

      def all_chains
        @chains_by_item_gate.values.flatten
      end

      def enumerate
        chains = all_chains
        @empty_domains = chains.select { |chain| chain.domain.empty? }.map do |chain|
          {item: chain.item, gate: chain.gate, shifts: chain.shifts.dup, recorded: chain.recorded.dup}
        end
        return [] if @empty_domains.any?

        domains = chains.map(&:domain)
        head, *rest = domains
        return [History.new(blank_assignments)] if head.nil?

        head.product(*rest).filter_map do |values|
          assignments = assign_values(chains, values)
          next unless count_slips_hold?(assignments)

          History.new(assignments)
        end.uniq
      end

      def assign_values(chains, values)
        chains.each_with_index.with_object(blank_assignments) do |(chain, index), assignments|
          assign_chain(chain, values[index], assignments)
        end
      end

      def assign_chain(chain, value, assignments)
        chain.shifts.each { |shift| assignments[shift][chain.item][chain.gate] = value }
      end

      def count_slips_hold?(assignments)
        @slips.all? { |slip| slip_holds?(slip, assignments) }
      end

      def slip_holds?(slip, assignments)
        return true if slip.named?

        matching = @item_numbers.count { |item| matches_slip?(slip, assignments, item) }
        matching == slip.count
      end

      def matches_slip?(slip, assignments, item)
        passed = assignments[slip.shift][item][slip.gate] == true
        slip.pass? ? passed : !passed
      end

      def blank_assignments
        @shifts.to_h { |shift| [shift, blank_shift_assignment] }
      end

      def blank_shift_assignment
        @item_numbers.to_h { |item| [item, Array.new(@gates)] }
      end

      class Chain # :nodoc:
        attr_accessor :domain
        attr_reader :item, :gate, :shifts, :recorded

        def initialize(item:, gate:, shifts:, domain:, recorded:)
          @item = item
          @gate = gate
          @shifts = shifts
          @domain = domain
          @recorded = recorded
        end
      end
    end

    # Consecutive shifts without a re-inspection permission share one
    # variable: an unpermitted gate can only repeat the prior shift's real
    # result, even when both tables left the cell blank.
    class CarryOverSolver < Solver # :nodoc:
      private

      def chain_groups(chains, item, gate)
        chains.each_cons(2).reduce([chains.first]) do |merged, (left, right)|
          if @ledger.permitted?(item, gate)
            merged + [right]
          else
            merge_chains(merged.last, right)
            merged
          end
        end
      end

      def merge_chains(left, right)
        left.shifts.concat(right.shifts)
        left.domain = left.domain & right.domain
        left.recorded.merge!(right.recorded)
      end
    end
  end
end
