# frozen_string_literal: true

module AASM
  module Workflow
    # Outcome of a planning run. Steps are ordered and replayable: each carries
    # the numbered action, the transition AASM actually adopted, the binding
    # report, and the guard/callback trace in callback order.
    class Plan
      attr_reader :status, :reason, :steps, :blockers, :frontier,
                  :diagnostics, :selected, :world

      def self.success(world:, steps:, selected:, diagnostics: [])
        new(status: :ok, world: world, steps: steps, selected: selected, diagnostics: diagnostics)
      end

      def self.blocked(world:, reason:, blockers: [], frontier: [], steps: [], diagnostics: [])
        new(status: :blocked, world: world, steps: steps, reason: reason,
            blockers: blockers, frontier: frontier, diagnostics: diagnostics)
      end

      def initialize(status:, world:, steps:, reason: nil, blockers: [], frontier: [],
                     diagnostics: [], selected: [])
        @status = status
        @world = world
        @steps = steps
        @reason = reason
        @blockers = blockers
        @frontier = frontier
        @diagnostics = diagnostics
        @selected = selected
      end

      def success?
        status == :ok
      end

      def blocked?
        !success?
      end

      def action_ids
        steps.map { |step| step[:action] }
      end

      def required_ids
        steps.select { |step| step[:required] }.map { |step| step[:action] }
      end

      def voluntary_ids
        steps.reject { |step| step[:required] }.map { |step| step[:action] }
      end

      def to_h
        {
          status: status,
          reason: reason,
          steps: steps,
          required: required_ids,
          voluntary: voluntary_ids,
          blockers: blockers,
          frontier: frontier,
          diagnostics: diagnostics,
          final: world.to_h
        }
      end

      def to_json(*args)
        require 'json'
        to_h.to_json(*args)
      end

      # Replays the plan on fresh copies of the given records. The replay must
      # adopt the same transition from every step and end with the same
      # resource signature; any divergence raises ReplayMismatch.
      def replay(records, tickets:, slips: {}, bypass: [], suspended: [], history: [])
        replay_on(records, tickets: tickets, slips: slips, bypass: bypass,
                  suspended: suspended, history: history)
      end

      def replay_on(records, tickets:, slips: {}, bypass: [], suspended: [], history: [])
        replay_world = World.build(
          records: records,
          tickets: tickets,
          slips: slips,
          recorder: Recorder.new,
          bypass: bypass,
          suspended: suspended,
          history: history
        )

        steps.each do |step|
          action = Action.new(**normalize_action_input(step[:action_input]))
          attempt = replay_world.fire(action)
          unless attempt.result.to_s == step[:result]
            raise ReplayMismatch, "action #{step[:action]} replayed as #{attempt.result}, expected #{step[:result]}"
          end
          next unless step[:transition]

          actual = attempt.transition
          expected = step[:transition]
          unless actual && actual[:from].to_s == expected[:from].to_s && actual[:to].to_s == expected[:to].to_s
            raise ReplayMismatch, "action #{step[:action]} adopted #{actual.inspect}, expected #{expected.inspect}"
          end
        end

        replay_world.finalize!
        expected = expected_signature
        unless replay_world.resource_summary == expected
          raise ReplayMismatch, "replay final resources differ"
        end
        replay_world
      end

      private

      def expected_signature
        {
          states: world.states_signature,
          tickets: world.tickets,
          held_ticket_owners: world.ledger.held_ticket_owners,
          slips: world.ledger.available_slip_kinds,
          custom: world.custom_signature
        }
      end

      def normalize_action_input(input)
        hash = input.each_with_object({}) do |(key, value), result|
          name = key.respond_to?(:to_sym) ? key.to_sym : key
          name = :record if name == :record_key
          result[name] = value
        end
        hash[:machine] = (hash[:machine] || :default).to_sym
        hash
      end
    end
  end
end
