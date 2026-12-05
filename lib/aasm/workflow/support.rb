# frozen_string_literal: true

module AASM
  module Workflow
    class Error < StandardError; end
    class PlanningError < Error; end
    class ReconstructionError < Error; end
    class ReplayMismatch < Error; end

    module WorkOrder
      module_function

      # Natural ordering for work-order numbers: "2" sorts before "10".
      def key(number)
        number.to_s.scan(/\d+|\D+/).map do |part|
          part.match?(/\A\d+\z/) ? [0, part.to_i, part.length] : [1, part]
        end
      end

      def compare(left, right)
        result = key(left) <=> key(right)
        result.zero? ? left.to_s <=> right.to_s : result
      end

      def sort(values)
        values.sort { |left, right| compare(left, right) }
      end
    end

    Action = Struct.new(
      :number, :record, :machine, :event, :required, :expected, :bypass,
      :dependencies, :labels, :metadata, keyword_init: true
    ) do
      def id
        number.to_s
      end

      def record_key
        record.to_s
      end

      def required?
        !!required
      end

      def bypass?
        !!bypass
      end

      def expected
        (self[:expected] || :ok).to_sym
      end

      def dependencies
        Array(self[:dependencies]).map(&:to_s)
      end

      def labels
        Array(self[:labels]).map(&:to_s)
      end

      def metadata
        self[:metadata] || {}
      end

      def to_h
        {
          number: number,
          record: record_key,
          machine: machine,
          event: event,
          required: required?,
          expected: expected,
          bypass: bypass?,
          dependencies: dependencies,
          labels: labels,
          metadata: metadata
        }
      end
    end

    # Execution context travels with guards, callbacks and binding events. It
    # charges ledger operations to the numbered action that caused them and
    # keeps the AASM event currently firing, including nested binding events.
    module Context
      KEY = :aasm_workflow_context

      module_function

      def current
        Thread.current[KEY]
      end

      def with(world:, action:, record:)
        previous = Thread.current[KEY]
        Thread.current[KEY] = {
          world: world,
          action: action,
          action_id: action&.id,
          record: record,
          record_key: world.key_for(record),
          events: []
        }
        yield
      ensure
        Thread.current[KEY] = previous
      end

      def world
        current && current[:world]
      end

      def action
        current && current[:action]
      end

      def action_id
        current && current[:action_id]
      end

      def record_key
        current && current[:record_key]
      end

      def event
        frame = current && current[:events].last
        frame && frame[:event]
      end

      def machine
        frame = current && current[:events].last
        frame && frame[:machine]
      end

      def with_event(machine:, event:)
        context = current
        return yield unless context

        context[:events] << { machine: machine.to_sym, event: event.to_sym, binding_probe: false }
        begin
          yield
        ensure
          context[:events].pop
        end
      end

      def with_binding_probe(machine:, event:)
        context = current
        return yield unless context

        context[:events] << { machine: machine.to_sym, event: event.to_sym, binding_probe: true }
        begin
          yield
        ensure
          context[:events].pop
        end
      end

      def pending_binding_event?(event)
        frame = current && current[:events].last
        !!(frame && frame[:binding_probe] && frame[:event].to_s == event.to_s)
      end
    end

    RecorderEvent = Struct.new(:kind, :action_id, :payload, keyword_init: true) do
      def to_h
        { kind: kind, action_id: action_id, **payload }
      end
    end

    class Recorder
      attr_reader :events

      def initialize(events: [])
        @events = events
      end

      def initialize_copy(other)
        super
        @events = other.events.map(&:dup)
      end

      def record(kind, action_id: nil, **payload)
        event = RecorderEvent.new(kind: kind, action_id: action_id, payload: payload)
        @events << event
        event
      end

      def ledger(operation, action_id: nil, **payload)
        record(:ledger, action_id: action_id, operation: operation, **payload)
      end

      def since(index)
        @events[index..] || []
      end

      def length
        @events.length
      end

      def to_a
        @events.map(&:to_h)
      end
    end

    # Observe invoker calls only while a workflow action is executing. Normal
    # AASM users are unaffected because Context.current is nil for them.
    module InvokerObservation
      # Keep AASM's own short-circuit semantics. An aggregate array invoker is
      # recorded separately from the individual guard that said no, so a plan
      # can still point at the actual guard method.
      def invoke
        context = AASM::Workflow::Context.current
        return super unless context

        aggregate = subject.is_a?(Array)
        label = AASM::Workflow.describe_subject(aggregate ? subject.first : subject)
        guard = options[:guard] || options[:unless]
        result = super
        context[:world].recorder.record(
          guard ? :guard : :callback,
          action_id: context[:action_id],
          event: AASM::Workflow::Context.event,
          machine: AASM::Workflow::Context.machine,
          subject: label,
          aggregate: aggregate,
          result: result,
          unless: !!options[:unless]
        )
        result
      rescue StandardError => error
        if context
          context[:world].recorder.record(
            :invocation_error,
            action_id: context[:action_id],
            event: AASM::Workflow::Context.event,
            machine: AASM::Workflow::Context.machine,
            subject: label,
            error: "#{error.class}: #{error.message}"
          )
        end
        raise
      end
    end

    # Record the transition AASM actually adopts, including transitions taken
    # by a binding event on another state machine.
    module TransitionObservation
      def execute(obj, *args)
        context = AASM::Workflow::Context.current
        if context
          context[:world].recorder.record(
            :transition,
            action_id: context[:action_id],
            event: AASM::Workflow::Context.event,
            machine: AASM::Workflow::Context.machine,
            from: self.from.nil? ? obj.aasm(event.state_machine.name).current_state : self.from,
            to: self.to
          )
        end
        super
      end
    end

    module EventObservation
      # Wrap the real AASM event fire so a plan can see the outcome of every
      # event, including the bound event AASM fires after the outer one. A
      # trial (may_fire?) only pushes a frame and is never a resource transition.
      def _fire(obj, options = {}, to_state = ::AASM::NO_VALUE, *args)
        context = AASM::Workflow::Context.current
        return super unless context

        if options[:test_only]
          AASM::Workflow::Context.with_event(machine: state_machine.name, event: name) do
            super
          end
        else
          from = obj.aasm(state_machine.name).current_state
          result = AASM::Workflow::Context.with_event(machine: state_machine.name, event: name) do
            super
          end
          context[:world].recorder.record(
            :event_outcome,
            action_id: context[:action_id],
            machine: state_machine.name,
            event: name,
            from: from,
            to: obj.aasm(state_machine.name).current_state,
            result: result,
            test_only: false,
            rejected: result.nil?
          )
          result
        end
      end
    end

    module_function

    def describe_subject(subject)
      case subject
      when Symbol, String
        subject.to_s
      when Proc
        location = subject.respond_to?(:source_location) ? subject.source_location : nil
        "proc@#{location ? location.join(':') : 'unknown'}"
      when Class
        subject.name || subject.to_s
      else
        subject.class.name
      end
    end
  end
end
