# frozen_string_literal: true

module AASM
  module Workflow
    # Local copies of the records handed to the planner. Plain AASM keeps the
    # current state in an InstanceBase stored in @aasm, so a fresh map plus an
    # explicit restore of the signed state keeps each branch independent.
    module RecordCloner
      module_function

      def machine_names(record)
        if record.respond_to?(:workflow_machine_names)
          record.workflow_machine_names
        else
          store = AASM::StateMachineStore.fetch(record.class, true)
          store ? store.machine_names.map(&:to_sym) : [:default]
        end
      end

      def machine_state(record, machine)
        record.aasm(machine).current_state
      rescue AASM::UnknownStateMachineError
        nil
      end

      def states(record)
        machine_names(record).to_h { |machine| [machine, machine_state(record, machine)] }
      end

      def copy(record)
        states = states(record)
        copy = record.dup
        copy.instance_variable_set(:@aasm, Concurrent::Map.new)
        if record.respond_to?(:workflow_before_clone)
          record.workflow_before_clone(copy)
        end
        states.each_pair do |machine, state|
          next if state.nil?
          copy.aasm(machine).current_state = state
        end
        if copy.respond_to?(:workflow_after_clone)
          copy.workflow_after_clone
        end
        copy
      end
    end
  end
end
