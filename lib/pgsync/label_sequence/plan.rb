module PgSync
  module LabelSequence
    class Error < PgSync::Error; end

    # inclusive integer interval [lo, hi]
    class NumberRange
      attr_reader :lo, :hi

      def initialize(lo, hi)
        raise Error, "Invalid range: #{lo}..#{hi}" if lo > hi
        @lo = lo
        @hi = hi
      end

      def intersect?(other)
        lo <= other.hi && other.lo <= hi
      end

      def contains?(value)
        lo <= value && value <= hi
      end

      def to_a
        [lo, hi]
      end

      def ==(other)
        other.is_a?(NumberRange) && lo == other.lo && hi == other.hi
      end
    end

    # snapshot of one physical database sequence
    class SequenceState
      attr_reader :key, :increment, :last_value, :is_called, :cache_size, :cycle, :min_value, :max_value

      def initialize(key:, increment:, last_value:, is_called:, cache_size:, cycle:, min_value:, max_value:)
        @key = key
        @increment = increment
        @last_value = last_value
        @is_called = is_called
        @cache_size = cache_size
        @cycle = cycle
        @min_value = min_value
        @max_value = max_value
      end

      # the value the next nextval() would return, derived from last_value/is_called
      def original_next
        is_called ? last_value + increment : last_value
      end

      def validate!
        raise Error, "Sequence #{key} is cyclic; only non-cycling sequences are supported" if cycle
        unless increment.is_a?(Integer) && increment > 0
          raise Error, "Sequence #{key} has increment #{increment.inspect}; only fixed positive increments are supported"
        end
        raise Error, "Sequence #{key} has CACHE #{cache_size}; only CACHE 1 sequences can be handed off" unless cache_size == 1
        raise Error, "Sequence #{key} original next value #{original_next} exceeds MAXVALUE #{max_value}" if original_next > max_value
      end
    end

    # explanation for why a candidate start was unavailable
    BlockDetail = Struct.new(:kind, :label, :lo, :hi, keyword_init: true)

    # blocked WINDOW-START indices k: a window starting at k covers k..k+demand-1
    class BlockedRange
      attr_reader :lo, :hi, :details

      def initialize(lo, hi, details)
        @lo = lo
        @hi = hi
        @details = details
      end
    end

    # formulaic collision with an already positioned window of another sequence;
    # never materialized, so a guarantee of millions stays O(1) per candidate
    class LatticeWindow
      attr_reader :details

      def initialize(first_k:, k_step:, count:, demand:, details:)
        @first_k = first_k
        @k_step = k_step
        @count = count
        @demand = demand
        @details = details
      end

      # smallest window start >= k that is not blocked by this window's collisions
      def skip(k)
        collision = first_collision_at_or_after(k)
        return k if collision.nil?
        return k if collision > k + @demand - 1

        if @k_step <= @demand
          # collision neighborhoods overlap into one contiguous blocked span
          last_collision + 1
        else
          # sparse points: jump over just this collision and re-check
          collision + 1
        end
      end

      def last_collision
        @first_k + @k_step * (@count - 1)
      end

      private

      # first collision step index whose value is >= k
      def first_collision_at_or_after(k)
        return @first_k if k <= @first_k

        offset = k - @first_k
        t = ceil_div(offset, @k_step)
        return nil if t >= @count

        @first_k + t * @k_step
      end

      def ceil_div(numerator, denominator)
        -((-numerator) / denominator)
      end
    end

    class Assignment
      attr_reader :key, :start, :increment, :count, :claims

      def initialize(key:, start:, increment:, count:, claims:)
        @key = key
        @start = start
        @increment = increment
        @count = count
        @claims = claims
      end

      def high
        start + increment * (count - 1)
      end

      def numbers
        count.times.map { |i| start + increment * i }
      end
    end

    class Rejection
      attr_reader :key, :rejected_start, :window_high, :details

      def initialize(key:, rejected_start:, window_high:, details:)
        @key = key
        @rejected_start = rejected_start
        @window_high = window_high
        @details = details
      end

      def reason
        case details.kind
        when :occupancy
          "#{details.label} blocks #{details.lo}..#{details.hi}"
        when :window
          "window of #{details.label} (#{details.lo}..#{details.hi}) intersects this phase"
        else
          "blocked"
        end
      end
    end

    class Plan
      attr_reader :assignments, :rejections

      def initialize(assignments:, rejections:)
        @assignments = assignments
        @rejections = rejections
      end

      def max_high
        assignments.map(&:high).max
      end

      def starts
        assignments.map(&:start)
      end
    end

    # Pure arithmetic planner. Never enumerates individual sequence values:
    # a reservation covering billions of numbers is one blocked range, jumped
    # over in O(1), and wide open space converges on the first DFS solution.
    class Planner
      # states:     key => SequenceState (already validated)
      # demands:    key => integer number of guaranteed values
      # occupancy:  key => Array<NumberRange> (retained rows, unsynced tables,
      #             claimed-but-unposted numbers, valid reservations, copied rows)
      # order:      Array<key> as listed on the handoff sheet (tie-break order)
      # claims:     key => Array of {table:, count:} sharing one physical sequence
      def initialize(states:, demands:, occupancy:, order:, claims: nil)
        @states = states
        @demands = demands
        @occupancy = occupancy
        @order = order
        @claims = claims || {}
        validate_inputs!
      end

      def plan
        @best = nil
        @best_max = nil
        search(0, {})
        raise Error, "No feasible label handoff: every candidate window is occupied, reserved, or past MAXVALUE" unless @best
        Plan.new(assignments: build_assignments(@best), rejections: build_rejections)
      end

      private

      def validate_inputs!
        missing = @order.select { |key| @states[key].nil? }
        raise Error, "Missing sequence state: #{missing.join(", ")}" if missing.any?

        @order.each do |key|
          demand = @demands[key]
          raise Error, "Sequence #{key} has no guaranteed count" unless demand.is_a?(Integer) && demand > 0
        end

        seen = Set.new
        @order.each do |key|
          raise Error, "Sequence #{key} listed more than once in handoff order" unless seen.add?(key)
        end
      end

      def search(position, windows)
        if position == @order.size
          accept(windows)
          return
        end

        key = @order[position]
        state = @states[key]
        demand = @demands[key]
        max_k = (state.max_value - state.original_next) / state.increment - (demand - 1)
        return if max_k < 0

        occupancy_blocked = merge_ranges(occupancy_blocked_ranges(key, demand, max_k))
        lattice_windows = lattice_windows(key, windows, demand)
        partial_max = windows.values.map { |w| w[:high] }.max

        k = 0
        while k <= max_k
          # alternate past occupancy ranges and lattice collisions until both clear
          loop do
            k = next_occupancy_feasible(occupancy_blocked, k, max_k)
            break if k.nil?

            moved = false
            lattice_windows.each do |window|
              next_k = window.skip(k)
              if next_k > k
                k = next_k
                moved = true
              end
            end
            break unless moved
          end
          break if k.nil? || k > max_k

          start = state.original_next + k * state.increment
          high = start + state.increment * (demand - 1)
          node_max = partial_max.nil? || high > partial_max ? high : partial_max
          if @best_max
            # a larger prefix maximum can never be improved by later sequences
            break if node_max > @best_max
            # at the same maximum, a lexicographically worse prefix cannot win;
            # but a smaller node_max must still be explored (it may lower the max)
            break if node_max == @best_max && lex_dominated?(windows, key, k)
          end

          search(position + 1, windows.merge(key => {start: start, high: high, k: k}))
          k += 1
        end
      end

      # smallest k >= cursor not covered by an occupancy blocked range, or nil
      def next_occupancy_feasible(blocked, cursor, max_k)
        blocked.each do |range|
          next if range.hi < cursor
          return cursor if cursor < range.lo

          cursor = range.hi + 1
        end
        cursor <= max_k ? cursor : nil
      end

      # primary objective: minimize the highest issued number
      # tie-break: earliest starts in handoff sheet order
      def accept(windows)
        candidate_max = windows.values.map { |w| w[:high] }.max
        if @best.nil?
          @best = windows
          @best_max = candidate_max
          return
        end

        return if candidate_max > @best_max
        if candidate_max < @best_max
          @best = windows
          @best_max = candidate_max
          return
        end

        @order.each do |key|
          if windows[key][:start] != @best[key][:start]
            @best = windows if windows[key][:start] < @best[key][:start]
            break
          end
        end
      end

      # once a full solution exists, a lexicographically larger prefix can never win
      def lex_dominated?(windows, key, k)
        return false unless @best
        windows.all? { |other, w| w[:start] >= @best[other][:start] } && k > @best[key][:k]
      end

      def occupancy_blocked_ranges(key, demand, max_k)
        state = @states[key]
        (@occupancy[key] || []).each_with_object([]).with_index do |(range, ranges), index|
          collision = interval_collision(state, range)
          next unless collision

          details = BlockDetail.new(
            kind: :occupancy,
            label: "occupancy[#{index}] #{range.lo}..#{range.hi}",
            lo: range.lo,
            hi: range.hi
          )
          add_blocked(ranges, key, state, demand, max_k, collision[0], collision[1], details)
        end
      end

      def lattice_windows(key, windows, demand)
        state = @states[key]
        windows.each_with_object([]) do |(other_key, window), acc|
          other = @states[other_key]
          lattice = lattice_collision(state, other, window[:start], @demands[other_key])
          next unless lattice

          first_k, k_step, count = lattice
          details = BlockDetail.new(
            kind: :window,
            label: other_key.to_s,
            lo: window[:start],
            hi: window[:high]
          )
          acc << LatticeWindow.new(first_k: first_k, k_step: k_step, count: count, demand: demand, details: details)
        end
      end

      # a collision at step index c blocks window starts in [c-(demand-1), c]
      def add_blocked(ranges, _key, _state, demand, max_k, collision_lo, collision_hi, details)
        lo = [collision_lo - (demand - 1), 0].max
        hi = [collision_hi, max_k].min
        return if lo > hi

        ranges << BlockedRange.new(lo, hi, details)
      end

      # explain, against the final chosen windows, why each earlier start was
      # unavailable. Only starts below the chosen one are reported, so abandoned
      # search branches never leak into the operator-facing explanation.
      def build_rejections
        @order.flat_map do |key|
          state = @states[key]
          demand = @demands[key]
          final_k = @best[key][:k]
          rejections = []

          (@occupancy[key] || []).each_with_index do |range, index|
            collision = interval_collision(state, range)
            next unless collision
            blocked_lo = [collision[0] - (demand - 1), 0].max
            blocked_hi = collision[1]
            next unless blocked_lo < final_k

            details = BlockDetail.new(
              kind: :occupancy,
              label: "occupancy[#{index}] #{range.lo}..#{range.hi}",
              lo: range.lo,
              hi: range.hi
            )
            # two boundary entries only; explain() merges them into one span
            [blocked_lo, [blocked_hi, final_k - 1].min].uniq.each do |blocked_k|
              rejections << rejection_at(state, demand, blocked_k, details)
            end
          end

          @best.reject { |other_key, _| other_key == key }.each do |other_key, window|
            other = @states[other_key]
            lattice = lattice_collision(state, other, window[:start], @demands[other_key])
            next unless lattice
            first_k, k_step, count = lattice
            details = BlockDetail.new(kind: :window, label: other_key.to_s, lo: window[:start], hi: window[:high])

            # only collisions whose blocked span reaches below final_k matter;
            # formula bounds keep a million-point window from being enumerated
            cutoff = final_k + (demand - 1)
            t_hi = [count - 1, floor_div(cutoff - 1 - first_k, k_step)].min
            next if t_hi < 0

            [0, t_hi].uniq.each do |t|
              blocked_k = [first_k + t * k_step - (demand - 1), 0].max
              next unless blocked_k < final_k

              rejections << rejection_at(state, demand, blocked_k, details)
            end
          end

          rejections
        end
      end

      def rejection_at(state, demand, blocked_k, details)
        start = state.original_next + blocked_k * state.increment
        Rejection.new(
          key: state.key,
          rejected_start: start,
          window_high: start + state.increment * (demand - 1),
          details: details
        )
      end

      def merge_ranges(ranges)
        ranges.sort_by(&:lo).each_with_object([]) do |range, merged|
          if merged.any? && range.lo <= merged.last.hi + 1
            previous = merged.last
            merged[-1] = BlockedRange.new(previous.lo, [previous.hi, range.hi].max, previous.details)
          else
            merged << range
          end
        end
      end

      # phase-matched points of this sequence inside range => contiguous k interval.
      # only points at or after the original next value can ever be issued, so a
      # range that starts below s0 is clamped to it instead of being dropped
      def interval_collision(state, range)
        s0 = state.original_next
        inc = state.increment
        base = range.lo > s0 ? range.lo : s0
        remainder = (base - s0) % inc
        first_point = remainder.zero? ? base : base + (inc - remainder)
        return nil if first_point > range.hi

        first_k = (first_point - s0) / inc
        last_k = (range.hi - s0) / inc
        [first_k, last_k]
      end

      # solve s0_i + k*inc_i = start_j + m*inc_j for k, with m in the other window.
      # k is a collision STEP INDEX of sequence i (not a window start), so its
      # upper bound is the max value itself, with no window-length subtraction.
      # returns [first_k, k_step, count] of colliding k values, or nil
      def lattice_collision(state_i, state_j, start_j, demand_j)
        inc_i = state_i.increment
        inc_j = state_j.increment
        s0_i = state_i.original_next
        g = inc_i.gcd(inc_j)
        delta = start_j - s0_i
        return nil unless (delta % g).zero?

        a = inc_i / g
        b = inc_j / g
        reduced = delta / g
        _g, x, y = extended_gcd(a, b)
        k0 = x * reduced
        m0 = -y * reduced

        max_collision_k = (state_i.max_value - s0_i) / inc_i
        t_min = [ceil_div(-k0, b), ceil_div(-m0, a)].max
        t_max = [
          floor_div(max_collision_k - k0, b),
          floor_div(demand_j - 1 - m0, a)
        ].min
        return nil if t_min > t_max

        [k0 + b * t_min, b, t_max - t_min + 1]
      end

      def extended_gcd(a, b)
        return [a, 1, 0] if b.zero?
        g, x1, y1 = extended_gcd(b, a % b)
        [g, y1, x1 - (a / b) * y1]
      end

      def ceil_div(numerator, denominator)
        -((-numerator) / denominator)
      end

      def floor_div(numerator, denominator)
        numerator / denominator
      end

      def build_assignments(windows)
        @order.map do |key|
          window = windows[key]
          Assignment.new(
            key: key,
            start: window[:start],
            increment: @states[key].increment,
            count: @demands[key],
            claims: @claims[key] || []
          )
        end
      end
    end
  end
end
