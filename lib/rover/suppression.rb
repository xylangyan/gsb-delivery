module Rover
  # Cell suppression planning for grouped summaries.
  #
  # Decides which cells of a grouped summary must be left blank so
  # protected counts cannot be derived from the published table,
  # previously published materials (history), and count bounds.
  #
  #   summary = df.group(:line, :shift).count
  #   plan = Rover::Suppression.plan(summary,
  #     keys: [:line, :shift],
  #     value: :count,
  #     totals: [:line, :shift],
  #     protect: [{line: "A", shift: "day"}],
  #     blankable: {{line: "A", shift: "day"} => 1, {line: "A", shift: "night"} => 1},
  #     history: [{name: "W46 weekly", ranges: [{covers: [{line: "A"}], value: 20}]}]
  #   )
  #   plan.public_table # Rover::DataFrame with blanked cells as nil
  #   plan.audit_table  # Rover::DataFrame with two witness tables per protected cell
  class Suppression
    class Error < StandardError; end

    INFINITY = Float::INFINITY

    attr_reader :loss, :blockers

    def self.plan(summary, keys:, value:, totals: [], protect: [], blankable: {}, bounds: nil, details: nil, history: [])
      new(summary, keys: keys, value: value, totals: totals, protect: protect, blankable: blankable, bounds: bounds, details: details, history: history)
    end

    def initialize(summary, keys:, value:, totals: [], protect: [], blankable: {}, bounds: nil, details: nil, history: [])
      @keys = keys.map(&:to_s)
      @value = value.to_s
      raise ArgumentError, "No keys given" if @keys.empty?

      summary = DataFrame.new(summary) unless summary.is_a?(DataFrame)
      missing = (@keys + [@value]) - summary.keys
      raise ArgumentError, "Missing keys: #{missing.join(", ")}" if missing.any?

      # template cells, one per summary row
      @cells = []
      cell_index = {}
      summary.each_row do |row|
        ck = row.slice(*@keys)
        raise ArgumentError, "Duplicate cell: #{ck}" if cell_index.key?(ck)
        cell_index[ck] = @cells.size
        @cells << {key: ck, value: check_count(row[@value])}
      end

      # atomic details every published range is measured against
      if details
        details = DataFrame.new(details) unless details.is_a?(DataFrame)
        atom_cols = details.keys - [@value]
        missing = @keys - atom_cols
        raise ArgumentError, "Details missing key columns: #{missing.join(", ")}" if missing.any?
        @atoms = details.each_row.map do |row|
          {keys: row.slice(*atom_cols), value: check_count(row[@value])}
        end
      else
        @atoms = @cells.map { |c| {keys: c[:key].dup, value: c[:value]} }
      end

      # map cells to their atoms and validate consistency
      @cell_atoms = @cells.map { [] }
      @atoms.each_with_index do |atom, ai|
        ci = cell_index[atom[:keys].slice(*@keys)]
        raise ArgumentError, "Detail row matches no summary cell: #{atom[:keys]}" unless ci
        @cell_atoms[ci] << ai
      end
      @cells.each_with_index do |cell, ci|
        sum = @cell_atoms[ci].sum { |ai| @atoms[ai][:value] }
        if sum != cell[:value]
          raise ArgumentError, "Details do not add up for cell #{cell[:key]}: #{sum} != #{cell[:value]}"
        end
      end

      # count bounds per atom
      @lo = Array.new(@atoms.size, 0)
      @hi = Array.new(@atoms.size, INFINITY)
      case bounds
      when nil
        # default: non-negative, unbounded above
      when Array
        b_lo, b_hi = bounds
        @lo.fill(b_lo || 0)
        @hi.fill(b_hi || INFINITY)
      when Hash
        bounds.each do |bk, bound|
          nbk = stringify_keys(bk)
          ai = @atoms.index { |a| a[:keys] == nbk }
          raise ArgumentError, "Bounds given for unknown detail: #{nbk}" unless ai
          b_lo, b_hi = bound
          @lo[ai] = b_lo || 0
          @hi[ai] = b_hi || INFINITY
        end
      else
        raise ArgumentError, "Invalid bounds"
      end
      @atoms.each_with_index do |atom, ai|
        raise ArgumentError, "Invalid bounds: #{@lo[ai]} > #{@hi[ai]}" if @lo[ai] > @hi[ai]
        if atom[:value] < @lo[ai] || atom[:value] > @hi[ai]
          raise ArgumentError, "Count #{atom[:value]} outside bounds for #{atom[:keys]}"
        end
      end

      # protected and blankable cells
      @required = protect.map { |pk| lookup_cell(cell_index, pk) }.uniq.sort
      blank_loss = {}
      blankable.each do |bk, l|
        raise ArgumentError, "Loss must be non-negative" if l < 0
        blank_loss[lookup_cell(cell_index, bk)] = l
      end
      @candidates = (blank_loss.keys - @required).sort
      @loss_of = {}
      (@required + @candidates).each { |ci| @loss_of[ci] = blank_loss[ci] || 0 }

      # ranges that are always public: totals and history
      @fixed = []
      totals.each do |spec|
        cols = Array(spec).map(&:to_s)
        bad = cols - @keys
        raise ArgumentError, "Total columns not in keys: #{bad.join(", ")}" if bad.any?
        groups = {}
        order = []
        @atoms.each_with_index do |atom, ai|
          comb = cols.to_h { |c| [c, atom[:keys][c]] }
          unless groups[comb]
            groups[comb] = []
            order << comb
          end
          groups[comb] << ai
        end
        order.each do |comb|
          idxs = groups[comb]
          label = comb.empty? ? "total" : "total(#{format_key(comb)})"
          @fixed << {name: label, source: :total, comb: comb, atoms: idxs, value: idxs.sum { |ai| @atoms[ai][:value] }, covers: nil}
        end
      end

      history.each_with_index do |material, mi|
        name = material[:name] || material["name"] || "history #{mi + 1}"
        ranges = (material[:ranges] || material["ranges"] || []).dup
        cells_hash = material[:cells] || material["cells"]
        cells_hash&.each { |ck, v| ranges << {covers: [ck], value: v} }
        ranges.each_with_index do |range, ri|
          covers = range[:covers] || range["covers"]
          value = check_count(range[:value] || range["value"])
          raise ArgumentError, "#{name}: range must cover something" if covers.nil? || covers.empty?
          matchers = covers.map { |m| stringify_keys(m) }
          idxs = @atoms.each_index.select do |ai|
            matchers.any? { |m| m.all? { |k, v| @atoms[ai][:keys][k] == v } }
          end
          raise ArgumentError, "#{name}: range covers no details" if idxs.empty?
          actual = idxs.sum { |ai| @atoms[ai][:value] }
          if value != actual
            raise ArgumentError, "#{name}: published value #{value} does not match details (#{actual})"
          end
          rname = ranges.size > 1 ? "#{name}##{ri + 1}" : name
          @fixed << {name: rname, source: :history, atoms: idxs, value: value, covers: matchers}
        end
      end

      compute
    end

    def feasible?
      !@blank_set.nil?
    end

    # cells that must be left blank, as key hashes in summary order
    def blanked
      ensure_feasible!
      @blank_set.map { |ci| @cells[ci][:key] }
    end

    # public table: summary with blanked cells as nil, plus total rows
    def public_table
      ensure_feasible!
      rows = @cells.each_with_index.map do |cell, ci|
        cell[:key].merge(@value => @blank_set.include?(ci) ? nil : cell[:value])
      end
      @fixed.each do |range|
        next unless range[:source] == :total
        rows << @keys.to_h { |k| [k, nil] }.merge(range[:comb]).merge(@value => range[:value])
      end
      DataFrame.new(rows, types: {@value => :object})
    end

    # internal checklist: two witness tables per protected cell proving
    # the count is still not uniquely determined
    def audit_table
      ensure_feasible!
      rows = []
      @required.each do |ci|
        label = format_key(@cells[ci][:key])
        [@witnesses[ci][:min], @witnesses[ci][:max]].each_with_index do |witness, wi|
          @atoms.each_with_index do |atom, ai|
            rows << atom[:keys].merge(
              "protected_cell" => label,
              "witness" => wi + 1,
              "protected_count" => witness[:value],
              @value => witness[:assignment][ai]
            )
          end
        end
      end
      DataFrame.new(rows)
    end

    private

    def compute
      queue = [[set_loss(@required), @required]]
      visited = {}
      @blank_set = nil
      until queue.empty?
        i = queue.each_index.min_by { |j| queue[j][0] }
        _, set = queue.delete_at(i)
        next if visited[set]
        visited[set] = true
        if feasible_set?(set)
          @blank_set = set
          break
        end
        @candidates.each do |ci|
          next if set.include?(ci)
          ns = (set + [ci]).sort
          queue << [set_loss(ns), ns] unless visited[ns]
        end
      end

      if @blank_set
        @loss = set_loss(@blank_set)
        @blockers = []
        solver = Solver.new(@atoms.size, @lo, @hi, constraints_for(@blank_set))
        @witnesses = {}
        @required.each do |ci|
          coeff = cell_coeff(ci)
          min_v, min_a = solver.optimize(coeff, :min)
          max_v, max_a = solver.optimize(coeff, :max)
          @witnesses[ci] = {min: {value: min_v, assignment: min_a}, max: {value: max_v, assignment: max_a}}
        end
      else
        # no feasible plan: report the already-public ranges responsible
        @blockers = []
        base_ranges = @fixed + never_blankable_ranges
        @required.each do |ci|
          next unless unique_under?(ci, base_ranges)
          current = base_ranges.dup
          base_ranges.each do |range|
            trial = current - [range]
            current = trial if unique_under?(ci, trial)
          end
          @blockers << {cell: @cells[ci][:key], ranges: current.map { |r| range_descriptor(r) }}
        end
      end
    end

    def feasible_set?(set)
      solver = Solver.new(@atoms.size, @lo, @hi, constraints_for(set))
      @required.all? do |ci|
        coeff = cell_coeff(ci)
        min_v = solver.optimize(coeff, :min)
        max_v = solver.optimize(coeff, :max)
        raise Error, "Public ranges are contradictory" if min_v.nil? || max_v.nil?
        min_v[0] < max_v[0]
      end
    end

    def unique_under?(ci, ranges)
      solver = Solver.new(@atoms.size, @lo, @hi, ranges.map { |r| [r[:atoms], r[:value]] })
      coeff = cell_coeff(ci)
      min_v = solver.optimize(coeff, :min)
      max_v = solver.optimize(coeff, :max)
      raise Error, "Public ranges are contradictory" if min_v.nil? || max_v.nil?
      min_v[0] == max_v[0]
    end

    def constraints_for(set)
      cons = @fixed.map { |r| [r[:atoms], r[:value]] }
      @cells.each_with_index do |cell, ci|
        cons << [@cell_atoms[ci], cell[:value]] unless set.include?(ci)
      end
      cons
    end

    def never_blankable_ranges
      ranges = []
      keep = @required + @candidates
      @cells.each_with_index do |cell, ci|
        next if keep.include?(ci)
        ranges << {name: "cell(#{format_key(cell[:key])})", source: :cell, atoms: @cell_atoms[ci], value: cell[:value], covers: [cell[:key]]}
      end
      ranges
    end

    def range_descriptor(range)
      {
        name: range[:name],
        source: range[:source],
        value: range[:value],
        covers: range[:covers] || range[:atoms].map { |ai| @atoms[ai][:keys] }
      }
    end

    def cell_coeff(ci)
      coeff = Array.new(@atoms.size, 0)
      @cell_atoms[ci].each { |ai| coeff[ai] = 1 }
      coeff
    end

    def set_loss(set)
      set.sum { |ci| @loss_of[ci] }
    end

    def ensure_feasible!
      return if feasible?

      details = @blockers.map do |blocker|
        names = blocker[:ranges].map { |r| r[:name] }
        reason = names.any? ? names.join(" + ") : "count bounds alone"
        "#{format_key(blocker[:cell])} is fixed by #{reason}"
      end
      raise Error, "No feasible suppression plan, do not publish: #{details.join("; ")}"
    end

    def lookup_cell(cell_index, key)
      nk = stringify_keys(key)
      bad = nk.keys - @keys
      raise ArgumentError, "Unknown key columns: #{bad.join(", ")}" if bad.any?
      raise ArgumentError, "Cell key must include exactly: #{@keys.join(", ")}" if nk.size != @keys.size
      ci = cell_index[nk]
      raise ArgumentError, "Unknown cell: #{nk}" unless ci
      ci
    end

    def check_count(value)
      raise ArgumentError, "Counts must be integers" unless value.is_a?(Integer)
      value
    end

    def stringify_keys(hash)
      hash.to_h { |k, v| [k.to_s, v] }
    end

    def format_key(key)
      key.map { |k, v| "#{k}=#{v}" }.join(", ")
    end

    # exact integer solver over atoms with equality ranges and bounds
    class Solver
      NODE_LIMIT = 100_000

      def initialize(count, lo, hi, constraints)
        @n = count
        @lo = lo.dup
        @hi = hi.dup
        @constraints = constraints
        @constrained = Array.new(@n, false)
        constraints.each { |idxs, _| idxs.each { |i| @constrained[i] = true } }
        # cap unconstrained atoms so witnesses stay concrete
        @n.times do |i|
          @hi[i] = @lo[i] + 1 if !@constrained[i] && @hi[i].infinite?
        end
      end

      # returns [optimal value, assignment] or nil if infeasible
      def optimize(coeff, sense)
        @coeff = coeff
        @sense = sense
        @best = nil
        @best_assign = nil
        @nodes = 0
        lo = @lo.dup
        hi = @hi.dup
        return nil unless propagate(lo, hi)
        search(lo, hi)
        @best && [@best, @best_assign]
      end

      private

      def search(lo, hi)
        @nodes += 1
        raise Error, "Suppression search too complex" if @nodes > NODE_LIMIT

        bound = 0
        if @sense == :min
          @n.times { |i| bound += lo[i] if @coeff[i] == 1 }
          return if @best && bound >= @best
        else
          @n.times { |i| bound += hi[i] if @coeff[i] == 1 }
          return if @best && bound <= @best
        end

        bi = nil
        bsize = nil
        @n.times do |i|
          next unless @constrained[i]
          size = hi[i] - lo[i]
          next if size <= 0
          if bsize.nil? || size < bsize
            bi = i
            bsize = size
          end
        end

        if bi.nil?
          assign = Array.new(@n)
          obj = 0
          @n.times do |i|
            v =
              if @constrained[i]
                lo[i]
              elsif @coeff[i] == 1 && @sense == :max
                hi[i]
              else
                lo[i]
              end
            assign[i] = v
            obj += v if @coeff[i] == 1
          end
          if @best.nil? || (@sense == :min ? obj < @best : obj > @best)
            @best = obj
            @best_assign = assign
          end
          return
        end

        mid = lo[bi] + (hi[bi] - lo[bi]) / 2
        halves = [[lo[bi], mid], [mid + 1, hi[bi]]]
        halves.reverse! if @coeff[bi] == 1 && @sense == :max
        halves.each do |a, b|
          nlo = lo.dup
          nhi = hi.dup
          nlo[bi] = a
          nhi[bi] = b
          search(nlo, nhi) if propagate(nlo, nhi)
        end
      end

      def propagate(lo, hi)
        loop do
          changed = false
          @constraints.each do |idxs, target|
            sum_lo = 0
            sum_hi = 0
            inf_hi = 0
            idxs.each do |i|
              sum_lo += lo[i]
              if hi[i].infinite?
                inf_hi += 1
              else
                sum_hi += hi[i]
              end
            end
            return false if target < sum_lo
            return false if inf_hi == 0 && target > sum_hi
            idxs.each do |i|
              nhi = target - (sum_lo - lo[i])
              if nhi < hi[i]
                return false if nhi < lo[i]
                hi[i] = nhi
                changed = true
              end
              others_inf = inf_hi - (hi[i].infinite? ? 1 : 0)
              if others_inf == 0
                nlo = target - (sum_hi - (hi[i].infinite? ? 0 : hi[i]))
                if nlo > lo[i]
                  return false if nlo > hi[i]
                  lo[i] = nlo
                  changed = true
                end
              end
            end
          end
          break unless changed
        end
        true
      end
    end
  end
end
