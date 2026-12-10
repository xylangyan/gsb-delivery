# frozen_string_literal: true

require 'json'
require_relative 'codec'
require_relative 'domain'
require_relative 'planner'
require_relative 'receiver'
require_relative 'ledger'
require_relative 'desk'

module RSolr
  module Intake
    # Executes the canonical GSB1109-PERSONAL-62439 intake exercise end to
    # end and assembles the artifact bundle consumed by Report/CLI.
    class Runner
      DEFAULT_DUPLICATE_DEMO = [
        { 'ticket_id' => 'T-002', 'repeats' => 10 },
        { 'ticket_id' => 'T-003', 'repeats' => 3 }
      ].freeze

      def initialize(spec)
        @spec = spec
        @planner = Planner.new(spec)
        @desk = Desk.new(spec)
        @duplicate_demo_spec = Array(spec.raw['duplicate_demo']).any? ?
                               spec.raw['duplicate_demo'] : DEFAULT_DUPLICATE_DEMO
      end

      def call
        plan_original = @planner.plan('original')
        plan_expanded = @planner.plan('expanded')

        original_base_assignment = plan_original.assignment
        expanded_assignment = plan_expanded.assignment

        @desk.register_version('v1', @spec.profile('original'), original_base_assignment)
        @desk.register_version('v2', @spec.profile('expanded'), expanded_assignment)

        v1_receipts = run_version('v1', plan_original.ticket_plans)
        sends_after_v1 = @desk.send_count

        duplicate_demo = run_duplicate_demo(v1_receipts)

        v2_receipts = run_version('v2', plan_expanded.ticket_plans)

        required_whatif = run_required_whatif(plan_original)

        affected_ids = plan_original.single_ticket
                                    .select { |entry| entry[:upgrades].any? }
                                    .map { |entry| entry[:ticket_id] }

        reconciliation = build_reconciliation(affected_ids, v1_receipts)

        {
          generated_at: Time.now.utc.iso8601,
          batch_id: @spec.batch_id,
          budget: @spec.budget,
          spec: @spec.raw,
          plans: {
            original: plan_original.to_h.merge(batch_id: @spec.batch_id),
            expanded: plan_expanded.to_h.merge(batch_id: @spec.batch_id)
          },
          runs: {
            original_actual: {
              version_id: 'v1',
              capacity: 'original',
              profile: @spec.profile('original').to_h,
              configuration: assignment_h(original_base_assignment),
              receipts: v1_receipts.map(&:to_h)
            },
            original_required_upgrade_whatif: {
              version_id: 'v1-required-upgrade',
              capacity: 'original',
              note: 'Cheapest signing that delivers every ticket under original quotas; cost exceeds the batch budget, so it is not submittable.',
              configuration: assignment_h(plan_original.required_assignment),
              cost: plan_original.required_cost,
              budget: @spec.budget,
              budget_overage: plan_original.budget_overage,
              receipts: required_whatif.map(&:to_h)
            },
            expanded: {
              version_id: 'v2',
              capacity: 'expanded',
              profile: @spec.profile('expanded').to_h,
              configuration: assignment_h(expanded_assignment),
              cost: plan_expanded.cost,
              receipts: v2_receipts.map(&:to_h)
            }
          },
          duplicate_demo: duplicate_demo,
          transport_counters: {
            unique_transmission_sends: @desk.send_count,
            sends_after_v1_batch: sends_after_v1,
            replay_hits: @desk.replay_count,
            duplicate_fetch_calls: duplicate_demo.sum { |entry| entry['repeats'] }
          },
          reconciliation: reconciliation,
          ledger: @desk.ledger.stats,
          answer: build_answer(plan_original, plan_expanded, v1_receipts, v2_receipts, affected_ids, reconciliation)
        }
      end

      private

      def run_version(version_id, ticket_plans)
        ticket_plans.map do |ticket_plan|
          ticket = ticket_plan.ticket
          @desk.submit(ticket, version_id, ticket_plan.route)
        end
      end

      def run_required_whatif(plan_original)
        profile = @spec.profile('original')
        assignment = plan_original.required_assignment
        receiver = Receiver.new(
          profile, assignment,
          version_id: 'v1-required-upgrade', batch_id: @spec.batch_id
        )
        plan_original.required_ticket_plans.map do |ticket_plan|
          ticket = ticket_plan.ticket
          fingerprint = Codec.fingerprint('v1-required-upgrade', ticket.id, Codec.canonical(ticket.pairs))
          receipt_id = "RCPT-V1REQ-#{ticket.id}-#{fingerprint[0, 10]}"
          receiver.receive(ticket, ticket_plan.route, fingerprint: fingerprint, receipt_id: receipt_id)
        end
      end

      def run_duplicate_demo(v1_receipts)
        by_ticket = v1_receipts.to_h { |receipt| [receipt.ticket_id, receipt] }
        @duplicate_demo_spec.map do |demo_spec|
          ticket_id = demo_spec['ticket_id']
          times = Integer(demo_spec['repeats'])
          original = by_ticket.fetch(ticket_id)
          returned = @desk.repeat_fetch(ticket_id, 'v1', times)
          {
            'ticket_id' => ticket_id,
            'version_id' => 'v1',
            'repeats' => times,
            'original_receipt_id' => original.receipt_id,
            'original_status' => original.status,
            'returned_receipt_ids' => returned.map(&:receipt_id),
            'all_same_receipt' => returned.all? { |receipt| receipt.receipt_id == original.receipt_id },
            'all_marked_replayed' => returned.all?(&:replayed?),
            'new_transport_sends' => 0
          }
        end
      end

      def build_reconciliation(affected_ids, v1_receipts)
        by_ticket = affected_ids.to_h do |ticket_id|
          [ticket_id, @desk.reconcile(ticket_id).map(&:to_h)]
        end
        old_receipts = affected_ids.to_h do |ticket_id|
          v1 = v1_receipts.find { |receipt| receipt.ticket_id == ticket_id }
          stored = @desk.ledger.receipt(v1.receipt_id)
          [ticket_id, { receipt_id: v1.receipt_id, queryable_after_version_change: !stored.nil?, status: stored&.status }]
        end
        {
          affected_ticket_ids: affected_ids,
          receipts_by_ticket: by_ticket,
          original_receipt_still_queryable: old_receipts
        }
      end

      def build_answer(plan_original, plan_expanded, v1_receipts, v2_receipts, affected_ids, reconciliation)
        v1_by_ticket = v1_receipts.to_h { |receipt| [receipt.ticket_id, receipt] }
        affected = plan_original.single_ticket.select { |entry| affected_ids.include?(entry[:ticket_id]) }.map do |entry|
          ticket_id = entry[:ticket_id]
          v1 = v1_by_ticket.fetch(ticket_id)
          upgrade = entry[:upgrades].first
          {
            ticket_id: ticket_id,
            original_receipt_id: v1.receipt_id,
            original_status: v1.status,
            actual_violations: v1.violations,
            required_key: upgrade&.dig(:key),
            required_upgrade: upgrade
          }
        end

        {
          batch_id: @spec.batch_id,
          budget: @spec.budget,
          original_capacity: {
            submittable_common_batch: plan_original.submittable,
            minimum_required_configuration: assignment_h(plan_original.required_assignment),
            minimum_required_cost: plan_original.required_cost,
            budget_overage: plan_original.budget_overage,
            affected_tickets: affected
          },
          expanded_capacity: {
            submittable_common_batch: plan_expanded.submittable,
            minimum_configuration: assignment_h(plan_expanded.assignment),
            minimum_cost: plan_expanded.cost,
            budget_headroom: @spec.budget - plan_expanded.cost,
            all_tickets_accepted: v2_receipts.all?(&:accepted?),
            accepted_receipt_ids: v2_receipts.map(&:receipt_id)
          },
          versioning: {
            versions: @desk.ledger.version_ids,
            duplicate_fetch_policy: 'same version + same query fingerprint returns the stored receipt without re-sending',
            cross_version_reconciliation: reconciliation[:receipts_by_ticket].transform_values { |receipts| receipts.map { |receipt| { version_id: receipt['version_id'], receipt_id: receipt['receipt_id'], status: receipt['status'] } } }
          }
        }
      end

      def assignment_h(assignment)
        return nil if assignment.nil?

        Codec.deep_stringify(assignment.to_h { |key, tier| [key, tier.to_h] })
      end
    end
  end
end
