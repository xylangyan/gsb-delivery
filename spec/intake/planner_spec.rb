# frozen_string_literal: true

require 'spec_helper'
require 'rsolr/intake'

RSpec.describe RSolr::Intake::Planner do
  SPEC_PATH = File.expand_path('../../data/intake_batch_62439.json', __dir__)

  let(:spec) { RSolr::Intake::BatchSpec.load(SPEC_PATH) }
  let(:planner) { described_class.new(spec) }

  describe 'canonical GSB1109-PERSONAL-62439 batch' do
    it 'encodes the intended catalogue and budget' do
      expect(spec.batch_id).to eq('GSB1109-PERSONAL-62439')
      expect(spec.budget).to eq(60)
      expect(spec.catalog.keys).to eq(%w[cat tag kw])
      expect(spec.catalog.tiers_for('cat').map(&:cap)).to eq([2, 4, 8])
      expect(spec.tickets.map(&:id)).to eq(%w[T-001 T-002 T-003 T-004 T-005 T-006])
    end

    describe 'original capacity' do
      let(:result) { planner.plan('original') }

      it 'has no budget-feasible common batch' do
        expect(result.submittable).to be(false)
        expect(result.search[:within_budget_configurations]).to eq(0)
      end

      it 'names the cheapest fully deliverable signing and its budget overage' do
        expect(result.required_cost).to eq(68)
        expect(result.budget_overage).to eq(8)
        expect(result.required_assignment.transform_values(&:id)).to eq(
          'cat' => 'cat-up', 'tag' => 'tag-up', 'kw' => 'kw-base'
        )
      end

      it 'rejects the two upgrade tickets under the signed base tiers with exact over-limit values' do
        base_by_ticket = result.ticket_plans.to_h { |plan| [plan.ticket.id, plan] }

        expect(base_by_ticket['T-003'].feasible).to be(false)
        expect(base_by_ticket['T-003'].violations).to contain_exactly(
          a_hash_including(type: 'body_bytes', actual: 231, limit: 200, excess: 31)
        )
        expect(base_by_ticket['T-004'].feasible).to be(false)
        expect(base_by_ticket['T-004'].violations).to contain_exactly(
          a_hash_including(type: 'body_bytes', actual: 231, limit: 200, excess: 31)
        )

        %w[T-001 T-002 T-005 T-006].each do |ticket_id|
          expect(base_by_ticket[ticket_id].feasible).to be(true)
        end
      end

      it 'shows each production ticket needing a different key upgrade alone' do
        requirements = result.single_ticket.to_h { |entry| [entry[:ticket_id], entry] }

        cat_upgrade = requirements['T-003'][:upgrades]
        expect(cat_upgrade.size).to eq(1)
        expect(cat_upgrade.first).to include(key: 'cat', fee_delta: 20, cap_delta: 2)
        expect(requirements['T-003'][:base_feasible]).to be(false)

        tag_upgrade = requirements['T-004'][:upgrades]
        expect(tag_upgrade.size).to eq(1)
        expect(tag_upgrade.first).to include(key: 'tag', fee_delta: 18, cap_delta: 2)
        expect(requirements['T-004'][:base_feasible]).to be(false)

        %w[T-001 T-002 T-005 T-006].each do |ticket_id|
          expect(requirements[ticket_id][:upgrades]).to be_empty
          expect(requirements[ticket_id][:base_feasible]).to be(true)
        end
      end

      it 'delivers every ticket under the required upgraded signing at original quotas' do
        required_plans = result.required_ticket_plans
        expect(required_plans.size).to eq(6)
        expect(required_plans.all?(&:feasible)).to be(true)
        star_routes = required_plans.select { |plan| %w[T-003 T-004].include?(plan.ticket.id) }
        expect(star_routes.map { |plan| plan.route.boundary }).to all(eq(5))
        expect(star_routes.map { |plan| [plan.route.address_bytes, plan.route.body_bytes] }).to all(eq([189, 189]))
      end
    end

    describe 'expanded body capacity' do
      let(:result) { planner.plan('expanded') }

      it 'finds the minimum-cost submittable configuration at base tiers' do
        expect(result.submittable).to be(true)
        expect(result.cost).to eq(30)
        expect(result.assignment.transform_values(&:id)).to eq(
          'cat' => 'cat-base', 'tag' => 'tag-base', 'kw' => 'kw-base'
        )
        expect(result.cost).to be <= spec.budget
      end

      it 'routes and delivers all six tickets within the expanded quotas and base caps' do
        expect(result.ticket_plans.size).to eq(6)
        result.ticket_plans.each do |plan|
          expect(plan.feasible).to be(true)
          route = plan.route
          caps = planner.caps_for(result.assignment)
          expect(route.violations(caps, spec.profile('expanded'))).to be_empty
          expect(route.address_bytes).to be <= spec.profile('expanded').address_bytes
          expect(route.body_bytes).to be <= spec.profile('expanded').body_bytes
        end
      end

      it 'keeps the two formerly blocked tickets at the base address caps via the larger body' do
        by_ticket = result.ticket_plans.to_h { |plan| [plan.ticket.id, plan] }
        expect(by_ticket['T-003'].route.address_counts['cat']).to eq(2)
        expect(by_ticket['T-004'].route.address_counts['tag']).to eq(2)
        expect(by_ticket['T-003'].route.body_bytes).to eq(231)
        expect(by_ticket['T-004'].route.body_bytes).to eq(231)
      end
    end

    describe 'generic mechanics' do
      it 'respects one tier per key and charges the full tier fee' do
        assignment = spec.catalog.base_assignment
        expect(spec.catalog.cost(assignment)).to eq(30)
        route = RSolr::Intake::Route.new(spec.ticket('T-006'), 4)
        caps = { 'cat' => 2, 'tag' => 2, 'kw' => 2 }
        expect(route.feasible?(caps, spec.profile('original'))).to be(true)
        over_cap = RSolr::Intake::Route.new(spec.ticket('T-006'), 5)
        expect(over_cap.violations(caps, spec.profile('original')).map { |v| v[:type] })
          .to include('address_occurrence_cap')
      end
    end
  end
end
