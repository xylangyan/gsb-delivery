# frozen_string_literal: true

module RSolr
  module Intake
    # One ticket's planned transmission under a signed tier assignment.
    TicketPlan = Struct.new(:ticket, :route, :feasible, :violations, :best_effort, keyword_init: true) do
      def to_h
        {
          ticket_id: ticket.id,
          feasible: feasible,
          best_effort: best_effort,
          violations: violations,
          route: route.to_h
        }
      end
    end

    # Outcome of solving one capacity profile for the whole batch.
    class PlanResult
      attr_reader :profile, :budget, :submittable, :assignment, :cost,
                  :ticket_plans, :required_assignment, :required_cost,
                  :required_ticket_plans, :single_ticket, :search

      def initialize(profile:, budget:, submittable:, assignment:, cost:,
                     ticket_plans:, required_assignment:, required_cost:,
                     required_ticket_plans:, single_ticket:, search:)
        @profile = profile
        @budget = budget
        @submittable = submittable
        @assignment = assignment
        @cost = cost
        @ticket_plans = ticket_plans
        @required_assignment = required_assignment
        @required_cost = required_cost
        @required_ticket_plans = required_ticket_plans
        @single_ticket = single_ticket
        @search = search
      end

      def budget_overage
        [required_cost - budget, 0].max
      end

      def to_h
        {
          profile: profile.to_h,
          budget: budget,
          submittable: submittable,
          minimum_configuration: assignment_h(assignment),
          minimum_cost: cost,
          ticket_plans: ticket_plans.map(&:to_h),
          required_configuration: assignment_h(required_assignment),
          required_cost: required_cost,
          budget_overage: budget_overage,
          required_ticket_plans: required_ticket_plans.map(&:to_h),
          single_ticket_requirements: single_ticket,
          search: search
        }
      end

      private

      def assignment_h(assignment)
        return nil if assignment.nil?

        assignment.to_h { |key, tier| [key, tier.to_h] }
      end
    end

    # Solves the batch signing problem:
    #   * every catalogue key signs exactly one tier for the whole batch;
    #   * the signed fee total must stay within the batch budget;
    #   * every ticket must have a boundary route whose address occurrence
    #     counts respect the signed caps and whose two wire channels respect
    #     the profile byte quotas.
    # The objective is the minimum total tier fee.
    class Planner
      def initialize(spec)
        @spec = spec
        @catalog = spec.catalog
      end

      def caps_for(assignment)
        assignment.to_h { |key, tier| [key, tier.cap] }
      end

      # Pick the concrete boundary route for a ticket.  Prefer legal routes
      # whose two channels are byte-balanced (deterministic tie-break toward
      # the address); fall back to the least-violating best-effort route.
      def choose_route(ticket, caps, profile)
        routes = (0..ticket.size).map { |boundary| Route.new(ticket, boundary) }
        legal = routes.select { |route| route.feasible?(caps, profile) }
        if legal.any?
          route = legal.min_by { |candidate| [(candidate.address_bytes - candidate.body_bytes).abs, -candidate.boundary] }
          [route, true]
        else
          route = routes.min_by { |candidate| [candidate.violation_score(caps, profile), -candidate.boundary] }
          [route, false]
        end
      end

      def evaluate_ticket(ticket, assignment, profile)
        caps = caps_for(assignment)
        route, feasible = choose_route(ticket, caps, profile)
        violations = route.violations(caps, profile)
        TicketPlan.new(
          ticket: ticket,
          route: route,
          feasible: feasible,
          violations: violations,
          best_effort: !feasible
        )
      end

      def evaluate(assignment, profile)
        @spec.tickets.map { |ticket| evaluate_ticket(ticket, assignment, profile) }
      end

      def deliverable?(assignment, profile)
        evaluate(assignment, profile).all?(&:feasible)
      end

      # Cheapest signing that delivers one ticket alone (used to name the exact
      # key upgrade each production ticket needs).
      def minimum_for_ticket(ticket, profile)
        best = nil
        @catalog.combinations.each do |assignment|
          plan = evaluate_ticket(ticket, assignment, profile)
          next unless plan.feasible

          cost = @catalog.cost(assignment)
          signature = assignment_signature(assignment)
          candidate_key = [cost, signature]
          best_key = best ? [best[:cost], best[:signature]] : nil
          if best.nil? || (candidate_key <=> best_key).negative?
            best = { cost: cost, signature: signature, assignment: assignment, plan: plan }
          end
        end
        best
      end

      def plan(profile_id, budget: @spec.budget)
        profile = @spec.profile(profile_id)
        combinations = @catalog.combinations
        base = @catalog.base_assignment

        evaluated = combinations.map do |assignment|
          plans = evaluate(assignment, profile)
          {
            assignment: assignment,
            cost: @catalog.cost(assignment),
            signature: assignment_signature(assignment),
            plans: plans,
            feasible: plans.all?(&:feasible)
          }
        end

        deliverable = evaluated.select { |entry| entry[:feasible] }
        within_budget = deliverable.select { |entry| entry[:cost] <= budget }
        chosen = within_budget.min_by { |entry| [entry[:cost], entry[:signature]] }
        required = deliverable.min_by { |entry| [entry[:cost], entry[:signature]] }

        single_ticket = @spec.tickets.map do |ticket|
          best = minimum_for_ticket(ticket, profile)
          base_plan = evaluate_ticket(ticket, base, profile)
          upgrades = describe_upgrades(base, best[:assignment])
          {
            ticket_id: ticket.id,
            base_feasible: base_plan.feasible,
            base_violations: base_plan.violations,
            minimum_cost_for_ticket: best[:cost],
            required_route: best[:plan].route.to_h,
            required_tiers: best[:assignment].to_h { |key, tier| [key, tier.to_h] },
            upgrades: upgrades
          }
        end

        search = {
          tier_combinations: combinations.size,
          deliverable_configurations: deliverable.size,
          within_budget_configurations: within_budget.size,
          budget: budget
        }

        if chosen
          PlanResult.new(
            profile: profile,
            budget: budget,
            submittable: true,
            assignment: chosen[:assignment],
            cost: chosen[:cost],
            ticket_plans: chosen[:plans],
            required_assignment: required[:assignment],
            required_cost: required[:cost],
            required_ticket_plans: required[:plans],
            single_ticket: single_ticket,
            search: search
          )
        else
          # No affordable common batch: report the cheapest fully deliverable
          # signing (which names the real over-limit configuration) and its
          # per-ticket results under the affordable base signing.
          base_plans = evaluate(base, profile)
          PlanResult.new(
            profile: profile,
            budget: budget,
            submittable: false,
            assignment: base,
            cost: @catalog.cost(base),
            ticket_plans: base_plans,
            required_assignment: required&.fetch(:assignment),
            required_cost: required&.fetch(:cost),
            required_ticket_plans: required&.fetch(:plans, []),
            single_ticket: single_ticket,
            search: search
          )
        end
      end

      def assignment_signature(assignment)
        @catalog.keys.map { |key| assignment.fetch(key).id }.join('|')
      end

      def describe_upgrades(base, required)
        @catalog.keys.filter_map do |key|
          base_tier = base.fetch(key)
          required_tier = required.fetch(key)
          next if base_tier.id == required_tier.id

          {
            key: key,
            from_tier: base_tier.to_h,
            to_tier: required_tier.to_h,
            fee_delta: required_tier.fee - base_tier.fee,
            cap_delta: required_tier.cap - base_tier.cap
          }
        end
      end
    end
  end
end
