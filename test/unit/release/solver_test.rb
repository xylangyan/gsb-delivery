# frozen_string_literal: true

require "test_helper"

class ReleaseSolverTest < Minitest::Test

  RuleSpec = PublicSuffix::Release::RuleSpec
  Constraint = PublicSuffix::Release::Constraint
  MinimumCostSolver = PublicSuffix::Release::MinimumCostSolver
  Planner = PublicSuffix::Release::Planner
  SignOffRow = PublicSuffix::Release::SignOffRow
  Classifier = PublicSuffix::Release::Classifier
  BookWriter = PublicSuffix::Release::BookWriter
  PUBLIC = PublicSuffix::Release::PUBLIC
  PRIVATE = PublicSuffix::Release::PRIVATE

  def spec(id, pattern, cost, section: PUBLIC, approved: true)
    RuleSpec.new(id: id, pattern: pattern, cost: cost, section: section, approved: approved)
  end

  def constraint(ref, order, accept, default_ok: false)
    Constraint.new(ref: ref, order: order, accept: accept, default_ok: default_ok)
  end

  def test_unique_witness_is_selected_at_its_cost
    variables = [spec("a", "a.example", 4), spec("b", "b.example", 9)]
    rows = [Object.new]
    constraints = [constraint(rows[0], [0], [0])]
    result = MinimumCostSolver.solve(variables, constraints)
    assert result.feasible
    assert_equal [0], result.selected_indices
    assert_equal 4, result.cost
  end

  def test_default_option_costs_nothing_and_selects_no_rules
    variables = [spec("a", "com", 10)]
    constraints = [constraint(Object.new, [0], [], default_ok: true)]
    result = MinimumCostSolver.solve(variables, constraints)
    assert result.feasible
    assert_empty result.selected_indices
    assert_equal 0, result.cost
  end

  def test_shared_rule_cost_is_paid_once
    variables = [spec("shared", "co.uk", 3), spec("other", "com", 1)]
    constraints = [
      constraint(Object.new, [0, 1], [0]),
      constraint(Object.new, [0], [0])
    ]
    result = MinimumCostSolver.solve(variables, constraints)
    assert result.feasible
    assert_equal [0], result.selected_indices
    assert_equal 3, result.cost
  end

  def test_conflicting_forced_witnesses_are_infeasible
    # Row 1 forces variable 0 and excludes higher-precedence variable 1;
    # row 2 forces variable 1.
    variables = [spec("w1", "region.example", 2), spec("w2", "*.app.region.example", 1)]
    c1 = constraint(Object.new, [1, 0], [0]) # w2 ranks above w1
    c2 = constraint(Object.new, [1], [1])
    result = MinimumCostSolver.solve(variables, [c1, c2])
    refute result.feasible
    assert_nil result.cost
  end

  def test_branching_finds_cheapest_alternative
    # A row can be won by expensive v0 or cheap v1; choose v1.
    variables = [spec("expensive", "a.example", 100), spec("cheap", "b.example", 1)]
    constraints = [constraint(Object.new, [0, 1], [0, 1])]
    result = MinimumCostSolver.solve(variables, constraints)
    assert result.feasible
    assert_equal [1], result.selected_indices
    assert_equal 1, result.cost
  end

  # Randomized end-to-end optimality against an exhaustive gem-backed oracle.
  def test_planner_matches_brute_force_optimum_on_random_well_formed_pools
    rng = Random.new(62473)
    trials = 24
    trials.times do |trial|
      rules = random_pool(rng)
      approved = rules.select(&:approved?)
      next if approved.size < 3

      hosts = random_hosts(rules, rng)
      target = approved.select { rng.rand(2) == 1 }
      target = approved if target.empty?
      readers = {
        PUBLIC  => Classifier.from_content(BookWriter.render(target), caliber: PUBLIC),
        PRIVATE => Classifier.from_content(BookWriter.render(target), caliber: PRIVATE)
      }

      rows = hosts.sample(12, random: rng).filter_map do |host|
        caliber = rng.rand(2) == 0 ? PUBLIC : PRIVATE
        receipt = readers[caliber].classify(host)
        SignOffRow.new(host: host, caliber: caliber, suffix: receipt.suffix,
                       domain: receipt.domain, registrable: receipt.registrable)
      end
      next if rows.empty?

      plan = Planner.new(rules: rules, signoff: rows).call
      oracle_cost = brute_force_cost(rules, rows)

      if oracle_cost.nil?
        refute plan.feasible, "trial #{trial}: oracle infeasible but planner feasible"
      else
        assert plan.feasible, "trial #{trial}: planner infeasible; stuck=#{plan.stuck.map(&:host).inspect}"
        assert_equal oracle_cost, plan.total_cost,
                     "trial #{trial}: planner #{plan.total_cost} != oracle #{oracle_cost}"
      end
    end
  end

  private

  def random_pool(rng)
    tld = "t#{rng.rand(4)}"
    patterns = [
      "#{tld}",
      "a.#{tld}",
      "x.a.#{tld}",
      "*.b.#{tld}",
      "!keep.a.#{tld}",
      "!special.#{tld}",
      "svc.#{tld}",
      "*.inner.svc.#{tld}",
      "!edge.inner.svc.#{tld}"
    ]
    patterns.delete_at(0) if rng.rand(2).zero? # avoid tld / *.tld key collision
    patterns.map.with_index do |pattern, index|
      RuleSpec.new(
        id: "r#{index}", pattern: pattern,
        section: rng.rand(10) < 2 ? PRIVATE : PUBLIC,
        cost: 1 + rng.rand(9),
        approved: rng.rand(20) != 0,
        source: "gen"
      )
    end
  end

  def random_hosts(rules, rng)
    hosts = []
    rules.each do |rule|
      base = rule.kind == :wildcard || rule.kind == :exception ? rule.key : rule.pattern
      hosts << base
      hosts << "www.#{base}"
      hosts << "h#{rng.rand(99)}.#{base}"
    end
    10.times { hosts << "rand#{rng.rand(50)}.t#{rng.rand(4)}" }
    hosts.uniq
  end

  def brute_force_cost(rules, rows)
    approved = rules.select(&:approved?)
    n = approved.size
    best = nil
    (0...(1 << n)).each do |mask|
      subset = approved.each_with_index.select { |_, index| (mask & (1 << index)) != 0 }.map(&:first)
      cost = subset.sum(&:cost)
      next if best && cost >= best

      readers = {
        PUBLIC  => Classifier.from_content(BookWriter.render(subset), caliber: PUBLIC),
        PRIVATE => Classifier.from_content(BookWriter.render(subset), caliber: PRIVATE)
      }
      if rows.all? { |row| row.matches_receipt?(readers[row.caliber].classify(row.raw_host)) }
        best = cost
      end
    end
    best
  end

end
