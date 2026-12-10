class Rollup
  module Ledger
    class Solver
      EPS = 1e-9

      class Segment
        attr_reader :window, :tickets
        attr_accessor :amount_domain, :count_domain

        def initialize(window)
          @window = window
          @tickets = []
          @amount_domain = [nil, nil]
          @count_domain = [nil, nil]
        end
      end

      class LinearConstraint
        attr_reader :metric, :indices, :constraint, :receipt, :coverage_index,
                    :window, :days

        def initialize(metric:, indices:, constraint:, receipt:, coverage_index:, window:, days:)
          @metric = metric
          @indices = indices
          @constraint = constraint
          @receipt = receipt
          @coverage_index = coverage_index
          @window = window
          @days = days
        end
      end

      class DaySolve
        attr_accessor :date, :day_window, :segments, :covered_windows, :uncovered_windows,
                      :coverage_complete, :conflicts, :amount_min, :amount_max,
                      :count_min, :count_max, :value, :count, :full_day_null,
                      :receipts, :all_tickets, :active_tickets, :source_entries,
                      :constraint_checks, :cross_day

        def amount_unique?
          !@amount_min.nil? && @amount_min == @amount_max
        end

        def count_unique?
          !@count_min.nil? && @count_min == @count_max
        end

        def feasible_range
          [@amount_min, @amount_max]
        end
      end

      def self.solve(date, receipts:, tickets:, assume_non_negative: true)
        solve_days([Support.coerce_date(date)], receipts: receipts, tickets: tickets,
                   assume_non_negative: assume_non_negative).fetch(Support.coerce_date(date))
      end

      def self.solve_days(dates, receipts:, tickets:, assume_non_negative: true)
        new(dates, receipts: receipts, tickets: tickets,
            assume_non_negative: assume_non_negative).solve
      end

      def initialize(dates, receipts:, tickets:, assume_non_negative:)
        @dates = Array(dates).map { |d| Support.coerce_date(d) }.uniq.sort
        @receipts = Array(receipts)
        @tickets = Array(tickets)
        @assume_non_negative = assume_non_negative
      end

      def solve
        day_windows = @dates.map { |d| TimeWindow.day(d) }
        global_start = day_windows.first.start
        global_end = day_windows.last.end
        global_window = TimeWindow.new(global_start, global_end)

        active_receipts = @receipts.reject(&:revoked?).select do |r|
          r.signature.nil? || r.valid_signature?
        end

        coverage_records = build_coverage_records(active_receipts, global_window)
        segments = build_segments(day_windows, coverage_records, global_start, global_end)
        assign_tickets(segments, global_window)

        domains = initialize_domains(segments)
        linear = build_linear_constraints(coverage_records, segments, domains)
        equality_conflict = eliminate_equalities(segments, domains, linear)
        propagation_conflict = equality_conflict || propagate(domains, linear)

        results = {}
        @dates.each_with_index do |date, day_index|
          day_window = day_windows[day_index]
          day_segments = segments.select { |s| s.window.start >= day_window.start && s.window.end <= day_window.end }
          solve_day(date, day_window, day_segments, coverage_records, active_receipts,
                    domains, linear, propagation_conflict, results)
        end
        results
      end

      private

      def build_coverage_records(receipts, global_window)
        records = []
        receipts.each do |receipt|
          receipt.coverages.each_with_index do |coverage, index|
            working = coverage.window.intersection(global_window)
            next unless working
            records << {
              receipt: receipt, coverage: coverage, index: index,
              window: coverage.window, working: working,
              cross_day: coverage.window.start < global_window.start || coverage.window.end > global_window.end
            }
          end
        end
        records
      end

      def build_segments(day_windows, coverage_records, global_start, global_end)
        boundaries = day_windows.flat_map { |w| [w.start, w.end] }
        boundaries += coverage_records.flat_map { |c| [c[:working].start, c[:working].end] }
        boundaries = boundaries.select { |t| t >= global_start && t <= global_end }.uniq.sort
        boundaries.each_cons(2).map { |s, e| Segment.new(TimeWindow.new(s, e)) }
      end

      def assign_tickets(segments, global_window)
        @tickets.select { |t| global_window.contains?(t.occurred_at) }.each do |ticket|
          next unless ticket.active?
          segment = segments.find { |s| s.window.contains?(ticket.occurred_at) }
          segment&.tickets << ticket
        end
      end

      def initialize_domains(segments)
        domains = {amount: [], count: []}
        segments.each do |segment|
          if segment.tickets.any?
            segment.count_domain = [segment.tickets.size, segment.tickets.size]
            segment.amount_domain = [Support.sum_amounts(segment.tickets),
                                    Support.sum_amounts(segment.tickets)]
          else
            segment.count_domain = [0, INFINITY]
            segment.amount_domain = @assume_non_negative ? [0, INFINITY] : [-INFINITY, INFINITY]
          end
          domains[:count] << segment.count_domain
          domains[:amount] << segment.amount_domain
        end
        domains
      end

      def build_linear_constraints(coverage_records, segments, _domains)
        constraints = []
        coverage_records.each do |record|
          working = record[:working]
          indices = segment_indices(segments, working)
          next if indices.empty?
          days = days_spanned(working)
          record[:coverage].constraints.each do |constraint|
            next if constraint.null?
            lc = LinearConstraint.new(
              metric: constraint.metric, indices: indices, constraint: constraint,
              receipt: record[:receipt], coverage_index: record[:index],
              window: working, days: days
            )
            constraints << lc
          end
        end
        constraints
      end

      def segment_indices(segments, window)
        indices = []
        segments.each_with_index do |segment, i|
          if segment.window.start >= window.start && segment.window.end <= window.end
            indices << i
          end
        end
        indices
      end

      def days_spanned(window)
        first = window.start.utc.to_date
        last = (window.end.utc - 1).to_date
        dates = []
        d = first
        while d <= last
          dates << d
          d += 1
        end
        dates
      end

      # Exact equality constraints (sums of atomic segments) plus physical ticket
      # totals form a linear system. Gauss-Jordan elimination pins every segment
      # the joint evidence determines uniquely; an inconsistent row is a conflict.
      def eliminate_equalities(segments, domains, linear)
        [:amount, :count].each do |metric|
          n = segments.size
          rows = []

          domains[metric].each_with_index do |domain, i|
            next unless domain[0] == domain[1] && numeric_bound?(domain[0])
            coeffs = Array.new(n, 0)
            coeffs[i] = 1
            rows << [coeffs, domain[0], nil]
          end

          linear.each do |lc|
            next unless lc.metric == metric && lc.constraint.operator == :eq
            coeffs = Array.new(n, 0)
            lc.indices.each { |i| coeffs[i] += 1 }
            rows << [coeffs, lc.constraint.value, lc]
          end

          next if rows.empty?

          result = gauss_jordan(rows, n)
          return result[:conflict_source] if result[:conflict_source]

          result[:forced].each do |i, (value, _source)|
            domain = domains[metric][i]
            if value < domain[0] - EPS || value > domain[1] + EPS
              return rows.find { |_c, _r, src| src }&.dig(2) || linear.first
            end
            domain[0] = value
            domain[1] = value
          end
        end
        nil
      end

      def numeric_bound?(value)
        value.is_a?(Numeric) && value != INFINITY && value != -INFINITY
      end

      def gauss_jordan(rows, n)
        matrix = rows.map { |coeffs, rhs, source| [coeffs.dup, rhs, source] }
        pivot_row = 0
        n.times do |col|
          pivot_index = matrix[pivot_row..].index { |row| row[0][col] != 0 }
          break unless pivot_index
          pivot_index += pivot_row
          matrix[pivot_row], matrix[pivot_index] = matrix[pivot_index], matrix[pivot_row]
          pivot = matrix[pivot_row]
          pivot_value = pivot[0][col]
          pivot[0] = pivot[0].map { |c| num_div(c, pivot_value) }
          pivot[1] = num_div(pivot[1], pivot_value)
          matrix.each_with_index do |row, row_index|
            next if row_index == pivot_row
            factor = row[0][col]
            next if factor == 0
            row[0] = row[0].map.with_index { |c, j| num_sub(c, num_mul(factor, pivot[0][j])) }
            row[1] = num_sub(row[1], num_mul(factor, pivot[1]))
          end
          pivot_row += 1
          break if pivot_row >= matrix.size
        end

        matrix.each do |coeffs, rhs, source|
          if coeffs.all? { |c| c == 0 } && !num_equal(rhs, 0)
            return {conflict_source: source}
          end
        end

        forced = {}
        matrix.each do |coeffs, rhs, _source|
          nonzero = coeffs.each_with_index.select { |c, _| c != 0 }
          next unless nonzero.size == 1
          forced[nonzero.first[1]] = [rhs, _source]
        end
        {forced: forced}
      end

      def num_div(a, b)
        return a if b == 1
        if a.is_a?(Integer) && b.is_a?(Integer)
          Rational(a, b)
        else
          a / b
        end
      end

      def num_mul(a, b)
        a * b
      end

      def num_sub(a, b)
        a - b
      end

      def num_equal(a, b)
        if a.is_a?(Float) || b.is_a?(Float)
          (a - b).abs <= EPS
        else
          a == b
        end
      end

      def propagate(domains, linear)
        contradiction = nil
        64.times do
          changed = false
          linear.each do |lc|
            doms = lc.indices.map { |i| domains[lc.metric][i] }
            slo = doms.sum { |d| d[0] }
            shi = doms.sum { |d| d[1] }
            alo, ahi = lc.constraint.allowed_bounds
            next if alo.nil?
            nlo = [slo, alo].max
            nhi = [shi, ahi].min
            if nlo > nhi
              contradiction = lc
              break
            end
            lc.indices.each do |i|
              others = lc.indices.reject { |j| j == i }
              olo = others.sum { |j| domains[lc.metric][j][0] }
              ohi = others.sum { |j| domains[lc.metric][j][1] }
              cand_lo = Support.bounds_sub(nlo, ohi) || -INFINITY
              cand_hi = Support.bounds_sub(nhi, olo) || INFINITY
              d = domains[lc.metric][i]
              new_lo = [d[0], cand_lo].max
              new_hi = [d[1], cand_hi].min
              if new_lo > new_hi
                contradiction = lc
                break
              end
              if new_lo != d[0] || new_hi != d[1]
                d[0] = new_lo
                d[1] = new_hi
                changed = true
              end
            end
            break if contradiction
          end
          break if contradiction || !changed
        end
        contradiction
      end

      def solve_day(date, day_window, day_segments, coverage_records, receipts,
                    domains, linear, propagation_conflict, results)
        solve = DaySolve.new
        solve.date = date
        solve.day_window = day_window
        solve.segments = day_segments

        day_records = coverage_records.select { |c| c[:working].intersection(day_window) }
        if day_records.empty?
          # No verification slices touch this UTC day: the full-day recalculation
          # scope is the whole day, so absence of evidence is a genuine empty day
          # rather than a half-verified one.
          solve.covered_windows = []
          solve.uncovered_windows = []
          solve.coverage_complete = true
        else
          merged = merge_windows(day_records.map { |c| c[:working].clip(day_window) })
          solve.covered_windows = merged
          solve.uncovered_windows = subtract_many(day_window, merged)
          solve.coverage_complete = solve.uncovered_windows.empty?
        end

        amount_lo = day_segments.sum { |s| s.amount_domain[0] }
        amount_hi = day_segments.sum { |s| s.amount_domain[1] }
        count_lo = day_segments.sum { |s| s.count_domain[0] }
        count_hi = day_segments.sum { |s| s.count_domain[1] }
        solve.amount_min = amount_lo
        solve.amount_max = amount_hi
        solve.count_min = count_lo
        solve.count_max = count_hi
        solve.value = amount_lo if amount_lo == amount_hi
        solve.count = count_lo if count_lo == count_hi

        day_receipts = receipts.select { |r| r.intersects_day?(date) }
        solve.receipts = day_receipts
        solve.source_entries = day_receipts.map do |r|
          {
            id: r.id, kind: r.kind, signer: r.signer, signature: r.signature,
            fingerprint: r.fingerprint, ticket_ids: r.ticket_ids,
            constraints: r.coverages.flat_map { |c| c.constraints.map(&:to_h) }
          }
        end

        day_tickets = @tickets.select { |t| t.date == date }
        solve.all_tickets = day_tickets
        solve.active_tickets = day_tickets.select(&:active?)

        solve.full_day_null = day_receipts.any? do |r|
          r.explicit_null && r.coverages.any? do |c|
            w = c.window.intersection(day_window)
            w && w.start == day_window.start && w.end == day_window.end
          end
        end

        conflicts = []
        if propagation_conflict && constraint_touches_day?(propagation_conflict, date)
          lc = propagation_conflict
          segment_domains = lc.indices.map { |i| domains[lc.metric][i] }
          conflicts << Conflict.new(
            date: date, kind: :inconsistent_constraints,
            message: "No common explanation: #{lc.receipt.id} slice##{lc.coverage_index} " \
                     "imposes #{lc.constraint.describe} on the same day ledger " \
                     "(joint with the other signed receipts and physical tickets)",
            details: {
              receipt_id: lc.receipt.id, coverage_index: lc.coverage_index,
              metric: lc.metric, constraint: lc.constraint.to_h,
              segment_domains: segment_domains.map { |lo, hi| [canonical_bound(lo), canonical_bound(hi)] },
              window: lc.window.to_h, dates: lc.days.map(&:iso8601)
            }
          )
        end
        solve.conflicts = conflicts
        solve.constraint_checks = linear.select { |lc| lc.days.include?(date) }.size
        solve.cross_day = day_records.any? { |c| c[:cross_day] }

        results[date] = solve
      end

      def canonical_bound(value)
        return "Infinity" if value == INFINITY
        return "-Infinity" if value == -INFINITY
        value
      end

      def constraint_touches_day?(lc, date)
        lc.days.include?(date)
      end

      def merge_windows(windows)
        sorted = windows.compact.sort_by(&:start)
        merged = []
        sorted.each do |window|
          if merged.any? && window.start <= merged.last.end
            last = merged.pop
            merged << TimeWindow.new(last.start, [last.end, window.end].max)
          else
            merged << window
          end
        end
        merged
      end

      def subtract_many(day_window, covered)
        pieces = [day_window]
        covered.each do |window|
          pieces = pieces.flat_map { |piece| piece.subtract(window) }
        end
        pieces.sort_by(&:start)
      end
    end
  end
end
