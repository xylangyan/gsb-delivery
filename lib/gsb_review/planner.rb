# frozen_string_literal: true

require_relative 'model'
require_relative 'evidence'

module GsbReview
  # 补查前的固定票单规划：
  # 1. 在票联排除后的剩余配置之间，找出所有“补入事实不同”的配置对；
  # 2. 一张票若有任一固定探针在两个配置下的投影不同，即能分开该对；
  # 3. 对所有“买得到且能分开”的对求最低总费用票集（票可覆盖多探针/多对，一票只收费一次）；
  # 4. 同价方案取“升序票号列表”字典序最小者；
  # 5. 买齐全部票仍无法分开的差异对，列为不可区分配置对；其余对仍按最低费用查。
  class Planner
    Pair = Struct.new(:a, :b, :cells, keyword_init: true) do
      def ids
        [a, b]
      end

      def to_h
        { 'configs' => [a, b], 'cells' => cells.map(&:to_h) }
      end
    end

    class Plan
      attr_reader :tickets, :total_cost, :required_pairs, :indistinguishable_pairs,
                  :separated_pair_count, :search

      def initialize(tickets:, total_cost:, required_pairs:, indistinguishable_pairs:, separated_pair_count:)
        @tickets = tickets
        @total_cost = total_cost
        @required_pairs = required_pairs
        @indistinguishable_pairs = indistinguishable_pairs
        @separated_pair_count = separated_pair_count
      end

      def chosen_ids
        tickets.map(&:id).sort
      end

      def to_h
        {
          'ticket_ids' => chosen_ids,
          'total_cost' => total_cost,
          'tickets' => tickets.map(&:to_h),
          'separable_pairs' => required_pairs.map(&:to_h),
          'indistinguishable_pairs' => indistinguishable_pairs.map(&:to_h)
        }
      end
    end

    attr_reader :case_, :runs, :survivor_ids, :runs_by_id

    def self.plan(case_, runs, survivor_ids)
      new(case_, runs, survivor_ids).plan
    end

    def initialize(case_, runs, survivor_ids)
      @case_ = case_
      @runs = runs
      @runs_by_id = runs.each_with_object({}) { |r, acc| acc[r.config_id] = r }
      @survivor_ids = survivor_ids.dup
    end

    def plan
      fill_pairs = differing_fill_pairs
      separable = []
      indistinguishable = []

      fill_pairs.each do |pair|
        if any_ticket_separates?(pair)
          separable << pair
        else
          indistinguishable << pair
        end
      end

      tickets = case_.tickets
      masks = tickets.map { |t| pair_coverage_mask(t, separable) }
      chosen_items = solve_min_cost(tickets, masks, separable.size)

      chosen_tickets = chosen_items.map { |idx| tickets[idx] }
      total_cost = chosen_tickets.sum(&:price)

      Plan.new(
        tickets: chosen_tickets.sort_by { |t| t.id.to_s },
        total_cost: total_cost,
        required_pairs: separable,
        indistinguishable_pairs: indistinguishable,
        separated_pair_count: fill_pairs.size
      )
    end

    # 两个配置在任一复核单元格上的 Fact 不同，即为“补入结果可区分”的对。
    def differing_fill_pairs
      ids = survivor_ids.sort_by(&:to_s)
      pairs = []
      ids.combination(2).each do |a, b|
        cells = differing_cells(a, b)
        pairs << Pair.new(a: a, b: b, cells: cells) if cells.any?
      end
      pairs
    end

    def differing_cells(config_a, config_b)
      run_a = runs_by_id[config_a]
      run_b = runs_by_id[config_b]
      row_count = [run_a.row_count, run_b.row_count].max
      cells = []
      case_.fields.each do |field|
        (1..row_count).each do |row|
          fact_a = run_a.fact_at(row, field)
          fact_b = run_b.fact_at(row, field)
          cells << CellRef.new(row, field, fact_a, fact_b) unless fact_a.same_as?(fact_b)
        end
      end
      cells
    end

    def any_ticket_separates?(pair)
      case_.tickets.any? { |t| ticket_separates_pair?(t, pair) }
    end

    def ticket_separates_pair?(ticket, pair)
      ticket.probes.any? do |probe|
        fact_a = runs_by_id[pair.a].fact_at(probe.row, probe.field)
        fact_b = runs_by_id[pair.b].fact_at(probe.row, probe.field)
        fact_a.observation(probe.granularity) != fact_b.observation(probe.granularity)
      end
    end

    def pair_coverage_mask(ticket, pairs)
      mask = 0
      pairs.each_with_index do |pair, i|
        mask |= (1 << i) if ticket_separates_pair?(ticket, pair)
      end
      mask
    end

    # 精确最小费用覆盖：DFS 枚举票子集，按 [总费用, 升序票号列表] 字典序取最优。
    # 费用均为正整数；候选规模是“有限个票”，分支限界足以覆盖本机复核场景。
    def solve_min_cost(tickets, masks, pair_count)
      return [] if pair_count.zero?

      full_mask = (1 << pair_count) - 1
      # 搜索顺序只影响剪枝效率，不影响最优解；覆盖多、价格低的票先分支。
      order = tickets.each_with_index
                     .sort_by { |t, i| [-masks[i].to_s(2).count('1'), t.price, t.id.to_s] }
                     .map { |_, i| i }

      best_key = nil # [cost, sorted_ids]
      best_chosen = nil

      dfs = lambda do |position, covered_mask, cost, chosen|
        if covered_mask == full_mask
          ids = chosen.map { |i| tickets[i].id }.sort
          key = [cost, ids]
          if best_key.nil? || (key <=> best_key).negative?
            best_key = key
            best_chosen = chosen.dup
          end
          return
        end
        return if position == order.size
        return if best_key && cost > best_key[0] # 票价为正：已超最优费用的分支不可能更优

        idx = order[position]
        ticket = tickets[idx]

        # 分支 1：买这张票（覆盖位取并集）
        new_cost = cost + ticket.price
        if best_key.nil? || new_cost <= best_key[0]
          dfs.call(position + 1, covered_mask | masks[idx], new_cost, chosen + [idx])
        end

        # 分支 2：不买
        dfs.call(position + 1, covered_mask, cost, chosen)
      end

      dfs.call(0, 0, 0, [])

      raise Error, '规划失败：所有票合起来仍无法覆盖可区分配置对' if best_chosen.nil?

      best_chosen.sort
    end

    # 供报告使用：某张票具体能分开哪些对（含触发差异的探针/单元格）。
    def separation_details(ticket, pairs)
      pairs.filter_map do |pair|
        hitting = ticket.probes.find do |probe|
          fa = runs_by_id[pair.a].fact_at(probe.row, probe.field)
          fb = runs_by_id[pair.b].fact_at(probe.row, probe.field)
          fa.observation(probe.granularity) != fb.observation(probe.granularity)
        end
        next unless hitting

        {
          'pair' => pair.ids,
          'probe' => hitting.to_h,
          'observations' => [
            runs_by_id[pair.a].fact_at(hitting.row, hitting.field).observation(hitting.granularity),
            runs_by_id[pair.b].fact_at(hitting.row, hitting.field).observation(hitting.granularity)
          ]
        }
      end
    end
  end

  # 一个差异单元格引用（报告/测试用）。
  CellRef = Struct.new(:row, :field, :fact_a, :fact_b) do
    def to_h
      { 'row' => row, 'field' => field }
    end
  end
end
