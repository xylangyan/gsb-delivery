# frozen_string_literal: true

require 'set'

module AASM
  module Workflow
    # A local copy of every record plus one ticket/slip ledger. Branches are
    # created with #dup and never share record or ledger objects.
    class World
      attr_reader :records, :ledger, :recorder, :attempts, :successful, :history, :suspended, :bypass

      def self.build(records:, tickets:, slips:, recorder:, bypass: [], suspended: [], history: [])
        copies = records.each_with_object({}) do |(key, record), result|
          result[key.to_s] = RecordCloner.copy(record)
        end
        ledger = Ledger.new(tickets: tickets, slips: slips, recorder: recorder)
        world = new(records: copies, ledger: ledger, recorder: recorder)
        normalize_bypass(bypass).each do |key, machine, enabled|
          if enabled
            world.set_bypass(key, machine, true)
          else
            world.withdraw_bypass(key, machine)
          end
        end
        suspended.each { |key| world.suspend(key) }
        history.each { |entry| world.declare_history(entry) }
        world
      end

      def self.normalize_bypass(entries)
        Array(entries).map do |entry|
          case entry
          when Hash
            [(entry[:record] || entry[:key]).to_s, (entry[:machine] || :default).to_sym, entry.fetch(:enabled, true)]
          when Array
            [entry[0].to_s, (entry[1] || :default).to_sym, entry[2].nil? ? true : entry[2]]
          else
            [entry.to_s, :default, true]
          end
        end
      end

      def initialize(records:, ledger:, recorder:, bypass: {})
        @records = records
        @ledger = ledger
        @recorder = recorder
        @attempts = Hash.new(0)
        @successful = Set.new
        @history = []
        @suspended = Set.new
        @bypass = bypass
        @ledger.attach(@recorder)
        rebind
      end

      def initialize_copy(other)
        super
        @records = other.records.transform_values { |record| RecordCloner.copy(record) }
        @ledger = other.ledger.dup
        @recorder = other.recorder.dup
        @attempts = other.attempts.dup
        @successful = other.successful.dup
        @history = other.history.dup
        @suspended = other.suspended.dup
        @bypass = other.bypass.dup
        @ledger.attach(@recorder)
        rebind
      end

      def key_for(record)
        return record.to_s if @records.key?(record.to_s)
        @records.each_pair { |key, candidate| return key if candidate.equal?(record) }
        raise ReconstructionError, "record #{record.inspect} is not in this world"
      end

      def record(key)
        @records.fetch(key.to_s)
      end
      alias target_for_key record

      def state(key, machine = :default)
        record(key).aasm(machine).current_state
      end

      def tickets
        @ledger.tickets
      end

      def suspended?(key)
        @suspended.include?(key.to_s)
      end

      def suspend(key)
        @suspended << key.to_s
      end

      def unsuspend(key)
        @suspended.delete(key.to_s)
      end

      def bypass_enabled?(key, machine = :default)
        !!@bypass[[key.to_s, machine.to_sym]]
      end

      # A bypass action needs either a world grant or the record's own attested
      # approval. An explicit withdrawal wins over both.
      def bypass_allowed?(key, machine = :default)
        pair = [key.to_s, machine.to_sym]
        return false if bypass_withdrawn?(key, machine)

        record = @records[key.to_s]
        !!(record && record.respond_to?(:workflow_bypass_active?) && record.workflow_bypass_active?(machine.to_sym))
      end

      def withdraw_bypass(key, machine = :default)
        pair = [key.to_s, machine.to_sym]
        @bypass.delete(pair)
        record = @records[key.to_s]
        record.workflow_withdraw(machine.to_sym) if record && record.respond_to?(:workflow_withdraw)
        @bypass[[key.to_s, machine.to_sym, :withdrawn]] = false
      end

      def bypass_withdrawn?(key, machine = :default)
        @bypass.key?([key.to_s, machine.to_sym, :withdrawn])
      end

      def set_bypass(key, machine, enabled)
        pair = [key.to_s, machine.to_sym]
        enabled ? @bypass[pair] = true : @bypass.delete(pair)
        record = @records[key.to_s]
        return unless record
        if enabled
          record.workflow_preapprove(machine.to_sym) if record.respond_to?(:workflow_preapprove)
        else
          record.workflow_withdraw(machine.to_sym) if record.respond_to?(:workflow_withdraw)
        end
      end

      def attempt_count(action_id)
        @attempts[action_id.to_s]
      end

      def successful_count
        @successful.length
      end

      def successful?(action_id)
        @successful.include?(action_id.to_s)
      end

      def declare_history(entry)
        normalized = normalize_history(entry)
        action_id = normalized[:action]
        @attempts[action_id] += 1 if action_id
        @recorder.record(:declared_history, action_id: action_id, **normalized)
        @history << normalized
      end

      # Run one numbered action. The checker may reject it; a rejection is left
      # in the recorder and in the attempt map.
      #
      # A binding event fires after AASM has already advanced the outer machine.
      # If the bound event's guard fails, we roll the resource snapshot back so
      # the failed action cannot leave a half-transition behind. Its evidence
      # stays in the recorder.
      def fire(action, event: action.event, machine: action.machine)
        target = record(action.record_key)
        machine = (machine || :default).to_sym
        from = target.aasm(machine).current_state
        ticket_before = @ledger.tickets
        start = @recorder.length

        if suspended?(action.record_key)
          @recorder.record(:action_skipped, action_id: action.id, record: action.record_key,
                           machine: machine, event: event, reason: :suspended)
          return attempt(action, :suspended, from, from, start, ticket_before, ticket_before)
        end
        if action.bypass? && !bypass_allowed?(action.record_key, machine)
          reason = bypass_withdrawn?(action.record_key, machine) ? :bypass_withdrawn : :bypass_not_granted
          @recorder.record(:action_skipped, action_id: action.id, record: action.record_key,
                           machine: machine, event: event, reason: reason)
          return attempt(action, reason, from, from, start, ticket_before, ticket_before)
        end

        @attempts[action.id] += 1
        @recorder.record(:action_start, action_id: action.id, record: action.record_key,
                         machine: machine, event: event, from: from,
                         required: action.required?, bypass: action.bypass?,
                         dependencies: action.dependencies, tickets_before: ticket_before)

        snapshot = resource_snapshot
        result = :ok
        error = nil
        begin
          AASM::Workflow::Context.with(world: self, action: action, record: target) do
            target.aasm(machine).fire(event)
          end
        rescue AASM::InvalidTransition => exception
          error = exception
          result = :rejected
        rescue StandardError => exception
          error = exception
          result = :error
        end

        events = @recorder.events[start..] || []
        binding_event = binding_option(target, action, machine)
        adopted = transition_for_event(events, machine, action.event)
        binding = binding_event && binding_report(events, binding_event)

        # A rejection is a real attempt and must leave no resource behind. If
        # the outer event moved a machine while a bound event was rejected,
        # restoring the snapshot rolls both machines back to the signed start.
        # An outer event can also return false yet leave an after callback's
        # ticket or slip behind; rejecting restores that too.
        outcome = event_outcome(events, machine, action.event)
        rejected = result == :rejected || result == :error ||
                   (binding_event && !binding_fired?(binding)) ||
                   (outcome && outcome[:rejected]) ||
                   failure_guards?(events)
        if rejected
          restore_resources(snapshot)
          result = :binding_rejected if binding_event
          result = :rejected if result == :ok
          adopted = nil
        end
        to = result == :ok ? target_for_key(action.record_key).aasm(machine).current_state : from
        @successful << action.id if result == :ok

        failures = guard_failures(events)
        @recorder.record(:action_end, action_id: action.id, record: action.record_key,
                         machine: machine, event: event, from: from, to: to,
                         result: result, tickets_after: @ledger.tickets,
                         failures: failures, binding: binding)

        attempt(action, result, from, to, start, ticket_before, @ledger.tickets,
                error: error, binding: binding, transition: adopted && {
                  from: adopted[:from], to: adopted[:to],
                  event: adopted[:event], machine: adopted[:machine]
                })
      end

      def states_signature
        @records.keys.sort.to_h do |key|
          record = @records[key]
          machines = RecordCloner.machine_names(record)
          [key, machines.to_h { |machine| [machine, record.aasm(machine).current_state] }]
        end
      end

      def custom_signature
        @records.keys.sort.to_h do |key|
          record = @records[key]
          [key, record.respond_to?(:workflow_signature) ? record.workflow_signature : nil]
        end
      end

      def signature
        {
          states: states_signature,
          ledger: @ledger.signature,
          suspended: @suspended.to_a.sort,
          bypass: @bypass.keys.map { |key, machine| [key.to_s, machine.to_s] }.sort,
          attempts: @attempts.keys.sort,
          successful: @successful.to_a.sort,
          custom: custom_signature
        }
      end

      # A compact, human-readable account of the differences that can affect a
      # later guard: machine states versus ticket and slip inventory.
      def resource_summary
        {
          states: states_signature,
          tickets: @ledger.tickets,
          held_ticket_owners: @ledger.held_ticket_owners,
          slips: @ledger.available_slip_kinds,
          custom: custom_signature
        }
      end

      def finalize!
        @records.each_value do |record|
          record.workflow_after_plan(self) if record.respond_to?(:workflow_after_plan)
        end
        self
      end

      def to_h
        {
          states: states_signature,
          tickets: @ledger.tickets,
          ledger: @ledger.snapshot,
          suspended: @suspended.to_a.sort,
          bypass: @bypass.keys.map { |key, machine| [key.to_s, machine.to_s] }.sort,
          attempted: @attempts.keys.sort,
          successful: @successful.to_a.sort,
          history: @history
        }
      end

      protected

      attr_reader :bypass

      private

      def rebind
        @records.each_value do |record|
          record.workflow_world = self if record.respond_to?(:workflow_world=)
        end
        @bypass.each do |key, machine|
          record = @records[key.to_s]
          next unless record
          if machine == :withdrawn
            record.workflow_withdraw(:default) if record.respond_to?(:workflow_withdraw)
          elsif record.respond_to?(:workflow_preapprove)
            record.workflow_preapprove(machine.to_sym)
          end
        end
      end

      def normalize_history(entry)
        hash = entry.respond_to?(:to_h) ? entry.to_h : entry
        {
          action: (hash[:action] && hash[:action].to_s),
          record: (hash[:record] || hash[:key])&.to_s,
          machine: (hash[:machine] && hash[:machine].to_sym),
          event: hash[:event],
          guard: hash[:guard]&.to_s,
          failures: Array(hash[:failures]).map(&:to_s),
          note: hash[:note],
          source: hash[:source]&.to_s
        }.reject { |_, value| value.nil? }
      end

      def resource_snapshot
        {
          records: @records.transform_values { |record| RecordCloner.copy(record) },
          ledger: @ledger.dup,
          attempts: @attempts.dup,
          successful: @successful.dup
        }
      end

      def restore_resources(snapshot)
        @records = snapshot[:records]
        @ledger = snapshot[:ledger]
        @attempts = snapshot[:attempts]
        @successful = snapshot[:successful]
        @ledger.attach(@recorder)
        rebind
      end

      def binding_option(target, action, machine)
        definition = target.class.aasm(machine).state_machine.events[action.event.to_sym]
        definition && definition.options[:binding_event]
      end

      def binding_fired?(report)
        !!(report && report[:fired] && report[:adopted] && !report[:rejected])
      end

      def transition_for_event(events, machine, event)
        entry = events.select do |candidate|
          candidate.kind == :transition &&
            candidate.payload[:machine].to_s == machine.to_s &&
            candidate.payload[:event].to_s == event.to_s
        end.last
        entry && entry.payload
      end

      def binding_report(events, binding_event)
        entries = events.select do |entry|
          entry.kind == :transition && entry.payload[:event].to_s == binding_event.to_s
        end
        outcomes = events.select do |entry|
          entry.kind == :event_outcome && entry.payload[:event].to_s == binding_event.to_s
        end
        outcome = outcomes.last && outcomes.last.payload
        {
          event: binding_event.to_sym,
          fired: !entries.empty?,
          rejected: !!(outcome && outcome[:rejected]),
          outcome: outcome && outcome.slice(:from, :to, :result, :rejected, :test_only),
          adopted: entries.last && entries.last.payload.slice(:from, :to, :event, :machine)
        }
      end

      def event_outcome(events, machine, event)
        entry = events.select do |candidate|
          candidate.kind == :event_outcome &&
            candidate.payload[:machine].to_s == machine.to_s &&
            candidate.payload[:event].to_s == event.to_s
        end.last
        entry && entry.payload
      end

      def guard_failures(events)
        events.select do |entry|
          entry.kind == :guard && !entry.payload[:result] && !entry.payload[:aggregate]
        end.map { |entry| entry.payload[:subject] }.uniq
      end

      def failure_guards?(events)
        events.any? do |entry|
          entry.kind == :guard && !entry.payload[:result] && !entry.payload[:aggregate]
        end
      end

      def attempt(action, result, from, to, start, tickets_before, tickets_after,
                  transition: nil, binding: nil, error: nil)
        events = @recorder.events[start..] || []
        Workflow::Attempt.new(
          action: action,
          result: result,
          ok: result == :ok,
          from: from,
          to: to,
          transition: transition,
          binding: binding,
          failures: guard_failures(events),
          trace: events.map(&:to_h),
          tickets_before: tickets_before,
          tickets_after: tickets_after,
          error: error
        )
      end
    end

    Attempt = Struct.new(
      :action, :result, :ok, :from, :to, :transition, :binding, :failures,
      :trace, :tickets_before, :tickets_after, :error,
      keyword_init: true
    ) do
      def to_h
        {
          action: action.id,
          required: action.required?,
          record: action.record_key,
          machine: action.machine,
          event: action.event,
          result: result,
          from: from,
          to: to,
          transition: transition,
          binding: binding,
          failures: failures,
          tickets_before: tickets_before,
          tickets_after: tickets_after,
          trace: trace,
          error: error && "#{error.class}: #{error.message}"
        }
      end
    end
  end
end
