module Geocoder
  module Survey
    # Replays a whole trip and inventories which receipt explanations can
    # jointly hold. All bearings are recomputed locally by BearingOffice;
    # legs present in the frozen ledger are never re-reduced.
    class Audit
      DEFAULT_SOLUTION_LIMIT = 50

      attr_reader :devices, :journals, :registry, :route, :ledger, :office

      def initialize(devices:, journals:, registry:, route:, ledger: nil,
                     office: nil, solution_limit: DEFAULT_SOLUTION_LIMIT)
        @devices = devices
        @journals = journals
        @registry = registry
        @route = route
        @ledger = ledger || FrozenLedger.new
        @office = office || BearingOffice.new(:devices => devices, :origins => registry)
        @solution_limit = solution_limit
        @receipts = journals.flat_map(&:receipts)
        @frozen_checks = freeze_historical_legs
      end

      def run
        active = @receipts.reject { |receipt| frozen?(receipt) }
        solutions_by_device = @devices.each_with_object({}) do |device, found|
          found[device] = solve(device, active)
        end
        solutions = solutions_by_device.values.flatten
        witness = solutions.empty? ? build_witness(active) : nil
        AuditReport.new(
          :route => @route,
          :devices => @devices,
          :receipts => @receipts,
          :frozen_checks => @frozen_checks,
          :journal_status => journal_status(active),
          :solutions => solutions,
          :solutions_truncated => solutions.size >= @solution_limit,
          :witness => witness,
          :evaluations => evidence_table(active)
        )
      end

      # Replay one reopened receipt under the exact device calibration and
      # origin pair that confirmed it historically.
      def reopen(device, from_origin_id, to_origin_id)
        @office.recompute(
          device, @registry[from_origin_id], @registry[to_origin_id]
        )
      end

      private

      def frozen?(receipt)
        @ledger.frozen?(receipt.from_place, receipt.to_place)
      end

      def freeze_historical_legs
        @receipts.select { |receipt| frozen?(receipt) }.map do |receipt|
          entry = @ledger.lookup(receipt.from_place, receipt.to_place)
          ok = entry[:octant] == receipt.octant &&
               (!receipt.looks_back? || entry[:back_octant].nil? ||
                entry[:back_octant] == receipt.back_octant)
          {
            :receipt => receipt.id,
            :segment => [receipt.from_place, receipt.to_place],
            :historical_octant => entry[:octant],
            :recorded_octant => receipt.octant,
            :device => entry[:device],
            :source => entry[:source],
            :consistent => ok
          }
        end
      end

      def candidates_for(device, receipts)
        receipts.each_with_object({}) do |receipt, table|
          table[receipt] = @office.explanations_for(receipt)
                                         .select { |explanation| explanation.device == device }
        end
      end

      def solve(device, receipts)
        return [Solution.new(device, {})] if receipts.empty?
        domains = candidates_for(device, receipts)
        return [] if domains.values.any?(&:empty?)
        solutions = []
        backtrack(domains, receipts, {}, solutions)
        solutions.uniq
      end

      def backtrack(domains, receipts, chosen, solutions)
        return if solutions.size >= @solution_limit
        return solutions << Solution.new(first_device(domains), chosen.dup) if receipts.empty?

        receipt = receipts.min_by { |candidate| domains[candidate].size }
        remaining = receipts - [receipt]

        domains[receipt].each do |explanation|
          next unless compatible?(chosen, explanation)
          chosen[receipt.id] = explanation
          backtrack(domains, remaining, chosen, solutions)
          chosen.delete(receipt.id)
        end
      end

      def first_device(domains)
        domains.values.flatten.first.device
      end

      # Display-coordinate constraint: every origin chosen for one place must
      # share identical displayed coordinates.
      def compatible?(chosen, explanation)
        [explanation.from_origin, explanation.to_origin].each do |origin|
          chosen.values.each do |other|
            [other.from_origin, other.to_origin].each do |prior|
              return false if prior.place_id == origin.place_id &&
                              prior.coordinates != origin.coordinates
            end
          end
        end
        true
      end

      def satisfiable?(receipts)
        @devices.any? { |device| !solve(device, receipts).empty? }
      end

      # Greedy minimal unsat core: keep deleting any receipt whose removal
      # still leaves an unexplainable remainder, until a fixed point. Every
      # receipt in the final core is essential: removing it makes the rest
      # jointly explainable.
      def minimal_core(receipts)
        core = receipts.dup
        changed = true
        while changed
          changed = false
          core.dup.each do |receipt|
            if !satisfiable?(core - [receipt])
              core.delete(receipt)
              changed = true
            end
          end
        end
        core
      end

      def build_witness(active)
        core = minimal_core(active)
        reasons = core.map do |receipt|
          evaluations = @office.evaluations_for(receipt)
          {
            :receipt => receipt.id,
            :segment => [receipt.from_place, receipt.to_place],
            :recorded_octant => receipt.octant,
            :recorded_back_octant => receipt.back_octant,
            :attempts => evaluations.map { |explanation|
              {
                :device => explanation.device.id,
                :calibration => explanation.device.calibration,
                :from_origin => explanation.from_origin.id,
                :to_origin => explanation.to_origin.id,
                :from_coordinates => explanation.from_origin.coordinates,
                :to_coordinates => explanation.to_origin.coordinates,
                :source => explanation.to_origin.source,
                :recomputed_octant => explanation.octant,
                :recomputed_bearing => explanation.bearing.round(4),
                :matches => explanation.matches?
              }
            }
          }
        end
        Witness.new(
          :receipts => core,
          :core_receipt_ids => core.map(&:id),
          :retained_loop => @route.closed_loop?,
          :reasons => reasons
        )
      end

      def journal_status(active)
        @journals.map do |journal|
          legs = active.select { |receipt| receipt.journal_id == journal.id }
          {
            :journal => journal.id,
            :explainable => satisfiable?(legs),
            :fully_frozen => legs.empty? && !journal.receipts.empty?,
            :receipt_ids => journal.receipts.map(&:id)
          }
        end
      end

      def evidence_table(active)
        active.each_with_object({}) do |receipt, table|
          table[receipt.id] = @office.evaluations_for(receipt).map(&:to_h)
        end
      end
    end

    # Structured result of a replay.
    class AuditReport
      attr_reader :route, :devices, :receipts, :frozen_checks, :journal_status,
                  :solutions, :solutions_truncated, :witness, :evaluations

      def initialize(route:, devices:, receipts:, frozen_checks:, journal_status:,
                     solutions:, solutions_truncated:, witness:, evaluations:)
        @route = route
        @devices = devices
        @receipts = receipts
        @frozen_checks = frozen_checks
        @journal_status = journal_status
        @solutions = solutions
        @solutions_truncated = solutions_truncated
        @witness = witness
        @evaluations = evaluations
      end

      def feasible?
        !@solutions.empty?
      end

      def frozen_consistent?
        @frozen_checks.all? { |check| check[:consistent] }
      end

      def to_h
        {
          :route => @route.id,
          :feasible => feasible?,
          :solutions_truncated => @solutions_truncated,
          :solution_count => @solutions.size,
          :frozen_legs => @frozen_checks,
          :journals => @journal_status,
          :solutions => @solutions.map(&:to_h),
          :witness => @witness&.to_h,
          :evidence => @evaluations
        }
      end
    end
  end
end
